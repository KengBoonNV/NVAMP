"""Daily DWS report from Metabase.

Runs one saved Metabase question over Metabase's REST API and stores the totals per machine and day
in `opsdw`, exactly as Performance reports -> Import daily report does with a downloaded file.
(REST with an API key rather than Metabase's MCP server: MCP needs a person to sign in through a
browser, and returns at most 2,000 rows per page.)

Settings (all three needed; without them nothing runs):
    NVAMP_METABASE_URL      https://metabase.example.com
    NVAMP_METABASE_API_KEY  secret; its Metabase group only needs to view that question
    NVAMP_METABASE_CARD     the question's number, from its address: /question/<number>-name
    NVAMP_METABASE_TIME     optional, HH:MM Singapore time (UTC+8, same as MY and PH); default 09:00.
                            "off" stops the daily run; people can still fetch from the page

The question may be either report NVAMP already reads: one row per scan (Device, Raw Weight, ...) or
the dim / weigh default summary (Device, Date, total_scans_by_device, weight_default, dim_default).
If it has date filters they are set to the day wanted, and missed days are caught up. If it has none
it runs as saved, and every finished day in the result is stored; today is always left out because it
isn't complete yet.

People can also fetch chosen dates from the page (`run(..., days=...)`). A question built in Metabase's
query builder can't take a date from outside, so for those the saved query is copied, its date
condition is swapped for the day wanted, and the copy is run. The saved question is never changed.
"""
from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import logging
import os
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool

log = logging.getLogger("nvamp.metabase")

TZ = timezone(timedelta(hours=8))
STATE = "sync/metabase"
CATCH_UP_DAYS = 7
MAX_PICKED_DAYS = 31
RETRY = timedelta(hours=1)
ROW_CAP = 1_048_575               # Metabase cuts downloads off here without saying so
STALE = timedelta(minutes=30)      # a run silent for this long was cut off by a restart
TICK_SECONDS = 300
TIMEOUT = 600
_TASKS: set[asyncio.Task] = set()


class SyncError(Exception):
    """Something the person setting this up can act on; the text is shown in NVAMP."""


# ---------------------------------------------------------------- settings

def config() -> dict | None:
    url = (os.getenv("NVAMP_METABASE_URL") or "").strip().rstrip("/")
    key = (os.getenv("NVAMP_METABASE_API_KEY") or "").strip()
    card = (os.getenv("NVAMP_METABASE_CARD") or "").strip()
    return {"url": url, "key": key, "card": card} if url and key and card else None


def run_time() -> tuple[int, int] | None:
    """When the daily run may start; None when it is switched off."""
    if (os.getenv("NVAMP_METABASE_TIME") or "").strip().lower() == "off":
        return None
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (os.getenv("NVAMP_METABASE_TIME") or "").strip())
    return (int(m[1]), int(m[2])) if m else (9, 0)


# ---------------------------------------------------------------- Metabase

def _request(cfg: dict, method: str, path: str, body: dict | None = None,
             denied: str = "The API key's group may not view this question"):
    """Open one request. http.client only speaks HTTP(S) to the configured host and never follows
    redirects, so the key can't be forwarded anywhere else."""
    import http.client
    u = urlsplit(cfg["url"])
    local = u.hostname in ("localhost", "127.0.0.1")
    if not u.hostname or not (u.scheme == "https" or (u.scheme == "http" and local)):
        raise SyncError("NVAMP_METABASE_URL must start with https://")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", cfg["card"]):
        raise SyncError("NVAMP_METABASE_CARD must be the question's number, e.g. 1234")
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = cls(u.hostname, u.port, timeout=TIMEOUT)
    headers = {"X-API-Key": cfg["key"], "User-Agent": "nvamp"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, u.path + path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = conn.getresponse()
    except (OSError, http.client.HTTPException) as e:
        conn.close()
        raise SyncError(f"Could not reach Metabase ({e.__class__.__name__})") from e
    if r.status not in (200, 202):
        conn.close()
        why = {401: "Metabase refused the API key", 403: denied,
               404: "Metabase has no question with this number"}.get(r.status, f"Metabase answered HTTP {r.status}")
        if 300 <= r.status < 400:
            why = "Metabase redirected the request; check NVAMP_METABASE_URL (a sign-in page may be in front of it)"
        raise SyncError(why)
    return conn, r


def date_filters(card: dict) -> list[dict]:
    return [p for p in card.get("parameters") or [] if str(p.get("type") or "").startswith("date/")]


def fill_filters(params: list[dict], day: date) -> list[dict]:
    """Set the question's date filters so the result covers `day`. An end date gets the day after,
    which works whether or not the question includes its end date: other days are dropped anyway."""
    out = []
    for p in params:
        kind, name = p["type"], f"{p.get('slug') or ''} {p.get('name') or ''}".lower()
        if kind in ("date/range", "date/all-options"):
            value = f"{day}~{day}"
        elif kind == "date/single":
            value = str(day + timedelta(days=1) if re.search(r"(^|[ _-])(end|to|until)([ _-]|$)", name) else day)
        else:
            raise SyncError(f"The question's date filter \"{p.get('name')}\" can't take a single day; "
                            "use a Single date, Date range or All options filter")
        out.append({**{k: p[k] for k in ("id", "type", "target", "slug", "name") if p.get(k) is not None}, "value": value})
    return out


_RELATIVE = {"time-interval", "relative-time-interval", "during"}
_COMPARE = {"=", "between", ">", ">=", "<", "<="}


def _date_field(clause: Any) -> Any:
    """The column of a date condition, or None when the clause is some other filter. Clauses are
    [op, column, ...] in older Metabase and [op, {options}, column, ...] in newer ones."""
    if not isinstance(clause, list) or len(clause) < 3:
        return None
    args = clause[2:] if isinstance(clause[1], dict) else clause[1:]
    if not args or not isinstance(args[0], list) or not args[0]:
        return None
    if clause[0] in _RELATIVE:
        return args[0]
    if clause[0] in _COMPARE and len(args) > 1 and all(
            (isinstance(a, str) and re.match(r"\d{4}-\d{2}-\d{2}", a))
            or (isinstance(a, list) and a and a[0] in ("relative-datetime", "absolute-datetime", "now")) for a in args[1:]):
        return args[0]
    return None


def query_for_day(query: Any, day: date) -> dict | None:
    """A copy of a query-builder question with its date condition set to `day`; None if it has none."""
    if not isinstance(query, dict):
        return None
    q, fields = copy.deepcopy(query), []

    def swap(clauses: list) -> list:
        out = []
        for c in clauses:
            if isinstance(c, list) and c and c[0] == "and":
                n = 2 if len(c) > 1 and isinstance(c[1], dict) else 1
                out.append(c[:n] + swap(c[n:]))
            elif (col := _date_field(c)) is not None:
                key = next((x for x in col[1:] if not isinstance(x, dict)), None)
                first = key not in fields
                fields.append(key)
                if first:  # ">= a" and "< b" on one column become a single condition
                    opt = [{"lib/uuid": str(uuid.uuid4())}] if isinstance(c[1], dict) else []
                    out.append(["between", *opt, col, str(day), str(day)])
            else:
                out.append(c)
        return out

    for stage in q.get("stages") or []:
        if isinstance(stage, dict) and isinstance(stage.get("filters"), list):
            stage["filters"] = swap(stage["filters"])
    inner = q.get("query")
    while isinstance(inner, dict):
        if isinstance(inner.get("filter"), list):
            got = swap([inner["filter"]])
            inner["filter"] = got[0]
        inner = inner.get("source-query")
    if len(set(map(str, fields))) > 1:
        raise SyncError("The question filters on more than one date column, so NVAMP can't tell which to change")
    return q if fields else None


def _fetch_card(cfg: dict) -> dict:
    conn, r = _request(cfg, "GET", f"/api/card/{cfg['card']}")
    try:
        card = json.loads(r.read())
    except ValueError as e:
        raise SyncError("Metabase didn't return the question; check NVAMP_METABASE_URL") from e
    finally:
        conn.close()
    if not isinstance(card, dict):
        raise SyncError("Metabase didn't return the question; check NVAMP_METABASE_URL")
    return card


def _fetch_totals(cfg: dict, params: list[dict], query: dict | None = None) -> dict:
    """Run the question (or `query`, a changed copy of it) and total it while it streams, so a 50 MB
    day is never held in memory."""
    import http.client
    if query is None:
        conn, r = _request(cfg, "POST", f"/api/card/{cfg['card']}/query/csv", {"parameters": params, "format_rows": False})
    else:
        conn, r = _request(cfg, "POST", "/api/dataset/csv", {"query": query, "format_rows": False}, denied=(
            "The API key's group may not run queries with other dates. In Metabase, give it the "
            "\"Create queries\" permission for the scans table"))
    try:
        return aggregate(csv.reader(io.TextIOWrapper(r, encoding="utf-8-sig", newline="")))
    except (OSError, http.client.HTTPException, UnicodeDecodeError, csv.Error) as e:
        raise SyncError(f"The download from Metabase was cut off ({e.__class__.__name__})") from e
    finally:
        conn.close()


# ---------------------------------------------------------------- reading the report (same rules as the page's importer)

_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def scan_dt(v: str) -> tuple[str, int | None] | None:
    t = v.strip()
    y = hr = None
    if m := re.match(r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{1,2}):\d{2})?", t):
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
        hr = int(m[4]) if m[4] else None
    elif (m := re.match(r"([A-Za-z]{3})[a-z]*\.? (\d{1,2}),? (\d{4})(?:,? (\d{1,2}):\d{2}(?::\d{2})?(?:\s*([AP])M)?)?", t, re.I)) \
            and m[1].lower() in _MONTHS:
        y, mo, d = int(m[3]), _MONTHS[m[1].lower()], int(m[2])
        if m[4]:
            hr = int(m[4])
            if m[5]:
                hr = hr % 12 + (12 if m[5].upper() == "P" else 0)
    if y is None:
        return None
    if hr == 24:  # Metabase shows the hour after midnight as 24:xx, under the day that starts then
        hr = 0
    try:
        return date(y, mo, d).isoformat(), hr
    except ValueError:
        return None


def _num(v: str) -> float | None:
    try:
        x = float(v.replace(",", ""))
        return x if abs(x) != float("inf") and x == x else None
    except ValueError:
        return None


def _zero(v: str) -> bool:
    return not _num(v)


def aggregate(rows: Iterable[list[str]]) -> dict:
    it = iter(rows)
    head = next(it, None)
    if not head:
        raise SyncError("Metabase returned an empty result")
    h = [c.strip().lower() for c in head]
    u = [re.sub(r"\s+", "_", c) for c in h]

    def ix(*names):
        return next((u.index(n) for n in names if n in u), -1)

    scan = "raw_weight" in u and "scan_datetime" in u
    if scan:
        col = {"Device": ix("device"), "Raw Weight": ix("raw_weight"), "Raw Length": ix("raw_length"),
               "Raw Width": ix("raw_width"), "Raw Height": ix("raw_height"), "Scan Datetime": ix("scan_datetime")}
    else:
        col = {"Device": ix("device", "device_id", "device_name"), "Date": ix("date", "day", "scan_date"),
               "total_scans_by_device": ix("total_scans_by_device", "total_scans", "scans"),
               "weight_default": ix("weight_default", "weight_default_count"),
               "dim_default": ix("dim_default", "dim_default_count", "dimension_default")}
    missing = [k for k, i in col.items() if i < 0]
    if missing:
        # a failed query comes back as JSON with HTTP 200/202, so it lands here too
        if head[0].lstrip().startswith("{"):
            raise SyncError("Metabase couldn't run the question; open it in Metabase to see the error")
        raise SyncError("The question's result is missing column(s): " + ", ".join(missing))
    c = list(col.values())
    lat, img = ix("latest_scan_flag"), ix("machine_image_flag")
    out: dict[tuple[str, str], dict] = {}
    n_rows = bad = 0
    for r in it:
        if not any(x.strip() for x in r):
            continue
        n_rows += 1
        if len(r) != len(head):
            bad += 1
            continue
        dev, dt = r[c[0]].strip(), scan_dt(r[c[5] if scan else c[1]])
        if not dev or not dt:
            bad += 1
            continue
        day, hr = dt
        a = out.get((dev, day))
        if a is None:
            a = out[dev, day] = {"dev": dev, "date": day, "n": 0, "dd": 0, "wd": 0}
            if scan:
                a.update(img=0, imgN=0, rs=0, h=[0] * 24)
        if not scan:
            n = _num(r[c[2]])
            if n is None:
                bad += 1
                continue
            a["n"] += round(n)
            a["wd"] += round(_num(r[c[3]]) or 0)
            a["dd"] += round(_num(r[c[4]]) or 0)
            continue
        a["n"] += 1
        a["wd"] += _zero(r[c[1]])
        a["dd"] += _zero(r[c[2]]) or _zero(r[c[3]]) or _zero(r[c[4]])
        if img >= 0 and (v := r[img].strip().lower()):
            a["imgN"] += 1
            a["img"] += v in ("1", "true")
        if lat >= 0:
            a["rs"] += r[lat].strip().lower() in ("0", "false")
        if hr is not None and hr < 24:
            a["h"][hr] += 1
    if n_rows >= ROW_CAP:
        raise SyncError("The report is too big: Metabase cut it off. Make the question cover fewer days or columns")
    return {"recs": [a for a in out.values() if a["n"]], "rows": n_rows, "bad": bad, "scan": scan}


# ---------------------------------------------------------------- matching devices to machines (as matchMachine in the page)

def _norm(s: Any) -> str:
    return str(s or "").strip().upper()


def dws_key(mid: str) -> tuple | None:
    p = _norm(mid).split("-")
    i = next((k for k, x in enumerate(p) if x in ("DWS", "BDWS")), -1)
    if i < 1 or i + 2 >= len(p):
        return None
    hub, num = re.sub(r"\d+$", "", p[i + 1].split("_")[-1]), re.match(r"\d+", p[i + 2])
    return (p[0], p[i], hub, int(num[0])) if hub and num else None


def match_machine(dev: str, machines: list[dict]) -> dict | None:
    d = _norm(dev)
    for m in machines:
        if _norm(m["id"]) == d:
            return m
    for m in machines:
        if d in [_norm(x) for x in m.get("extIds") or []]:
            return m
    live = [m for m in machines if m.get("status") != "Decommissioned"]
    c = [m for m in live if d.startswith(_norm(m["id"]) + "-")]
    if len(c) == 1:
        return c[0]
    p = d.split("-")
    if len(p) > 3:
        c = [m for m in machines if (q := _norm(m["id"]).split("-"))[0] == p[0] and q[2:] == p[2:]]
        if len(c) == 1:
            return c[0]
    if k := dws_key(d):
        c = [m for m in live if dws_key(m["id"]) == k]
        if len(c) == 1:
            return c[0]
    return None


def merge_day(cur: dict | None, r: dict, country: str) -> dict:
    scan = "h" in r
    if cur is None:
        m = re.match(r"([A-Z]{2})-", _norm(r["dev"]))
        return {"n": r["n"], "wd": r["wd"], "dd": r["dd"], "dev": r["dev"], "c": m[1] if m else country,
                **{k: (r[k] if scan else None) for k in ("img", "imgN", "rs", "h")}}
    o = {**cur, "n": cur["n"] + r["n"], "wd": cur["wd"] + r["wd"], "dd": cur["dd"] + r["dd"]}
    if scan:
        o.update(img=cur["img"] + r["img"], imgN=cur["imgN"] + r["imgN"], rs=cur["rs"] + r["rs"],
                 h=[a + b for a, b in zip(cur["h"], r["h"])])
    return o


# ---------------------------------------------------------------- saving

async def _store(store, totals: dict, keep) -> dict:
    """Save the days `keep(day)` accepts. Returns what happened, for the status line."""
    machines = [{**d, "id": i} for i, d in await store.list_coll("machines")]
    st = await store.get_doc("settings/app") or {}
    groups: dict[tuple[str, str], dict] = {}
    unmatched, matched, days = set(), set(), set()
    links: dict[str, dict | None] = {}
    for r in totals["recs"]:
        if not keep(r["date"]):
            continue
        if r["dev"] not in links:
            links[r["dev"]] = match_machine(r["dev"], machines)
        m = links[r["dev"]]
        if not m:
            unmatched.add(r["dev"])
            continue
        country = m.get("country") or (st.get("siteCountry") or {}).get(m.get("site")) or st.get("defaultCountry") or "SG"
        g = groups.setdefault((m["id"], r["date"][:7]), {"machineId": m["id"], "country": country, "month": r["date"][:7], "days": {}})
        g["days"][r["date"]] = merge_day(g["days"].get(r["date"]), r, country)
    scans = 0
    for (mid, month), g in groups.items():
        path = f"opsdw/{mid}_{month}"
        old = await store.get_doc(path)
        have = (old or {}).get("days") or {}
        # the summary report has no hourly, image or rescan figures: don't let it wipe a day that has them
        new = {d: v for d, v in g["days"].items() if v["h"] or not (have.get(d) or {}).get("h")}
        scans += sum(v["n"] for v in g["days"].values())
        matched.add(mid)
        days.update(g["days"])
        if not new:
            continue
        if old is None:
            src = "Metabase DWS scans" if totals["scan"] else "Metabase dim/weigh default"
            await store.set_doc(path, {"source": src + " (daily sync)", **g}, "metabase-sync")
        else:
            await store.update_doc(path, {"days": new}, "metabase-sync")
    return {"days": sorted(days), "machines": len(matched), "scans": scans, "unmatched": sorted(unmatched), "bad": totals["bad"]}


def _now() -> datetime:
    return datetime.now(TZ)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None) -> datetime | None:
    try:
        return datetime.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def _put_state(store, patch: dict) -> None:
    await store.set_doc(STATE, {**(await store.get_doc(STATE) or {}), **patch}, "metabase-sync")


def wanted_days(last_day: str | None, today: date) -> list[date]:
    """Yesterday, plus any days missed since the last success (at most a week)."""
    end = today - timedelta(days=1)
    start = end
    if last_day:
        start = min(end, max(date.fromisoformat(last_day) + timedelta(days=1), end - timedelta(days=CATCH_UP_DAYS - 1)))
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _running(st: dict) -> bool:
    beat = _parse(st.get("beatAt") or st.get("startedAt"))
    return bool(st.get("running") and beat and _now() - beat < STALE)


async def _claim(store, by: str, picked: list[date] | None) -> bool:
    """Mark the run as started. With several replicas the last writer wins and the others stand down.
    `startedAt` paces the daily run's retries, so a fetch of chosen dates leaves it alone."""
    if _running(await store.get_doc(STATE) or {}):
        return False
    token, now = secrets.token_hex(8), _iso(_now())
    await _put_state(store, {"running": True, "beatAt": now, "by": by, "token": token,
                             "progress": {"from": str(picked[0]), "to": str(picked[-1]), "done": 0, "of": len(picked)} if picked else None,
                             **({} if picked else {"startedAt": now})})
    await asyncio.sleep(1)
    return (await store.get_doc(STATE) or {}).get("token") == token


def _add(result: dict, got: dict) -> None:
    result["days"] = sorted({*result["days"], *got["days"]})
    result["unmatched"] = sorted({*result["unmatched"], *got["unmatched"]})
    result["machines"] = max(result["machines"], got["machines"])
    result["scans"] += got["scans"]
    result["bad"] += got["bad"]


async def _log_run(store, what: str, result: dict) -> None:
    days = result["days"]
    await store.set_doc(f"syslog/{_now():%Y-%m-%d-%H%M%S}-metabase", {"t": _iso(_now()), "msg": (
        f"{what}: {result['scans']:,} DWS scans for {result['machines']} machine(s), {', '.join(days[-MAX_PICKED_DAYS:])}."
        + (f" Not matched to a machine: {', '.join(result['unmatched'][:20])}." if result["unmatched"] else ""))}, "metabase-sync")


def picked_days(start: date, end: date, today: date) -> list[date]:
    if end < start:
        raise SyncError("The From date must be on or before the To date")
    if end >= today:
        raise SyncError("Pick dates up to yesterday; today isn't complete yet")
    n = (end - start).days + 1
    if n > MAX_PICKED_DAYS:
        raise SyncError(f"Pick at most {MAX_PICKED_DAYS} days at a time")
    return [start + timedelta(days=i) for i in range(n)]


async def run_days(store, by: str, days: list[date]) -> None:
    """Fetch chosen dates, one at a time. Kept apart from the daily run: its status and schedule don't move."""
    cfg = config()
    if not cfg or not await _claim(store, by, days):
        return
    result: dict = {"days": [], "machines": 0, "scans": 0, "unmatched": [], "bad": 0}
    out: dict = {"from": str(days[0]), "to": str(days[-1]), "ok": True, "error": ""}
    want = {str(d) for d in days}
    try:
        card = await run_in_threadpool(_fetch_card, cfg)
        filters = date_filters(card)
        if filters or query_for_day(card.get("dataset_query"), days[0]):
            for i, day in enumerate(days):
                q = None if filters else query_for_day(card["dataset_query"], day)
                totals = await run_in_threadpool(_fetch_totals, cfg, fill_filters(filters, day), q)
                _add(result, await _store(store, totals, lambda d, w=str(day): d == w))
                await _put_state(store, {"beatAt": _iso(_now()), "progress": {
                    "from": out["from"], "to": out["to"], "done": i + 1, "of": len(days)}})
        else:  # nothing to set: take what the question returns as saved
            totals = await run_in_threadpool(_fetch_totals, cfg, [])
            _add(result, await _store(store, totals, lambda d: d in want))
            if not result["days"]:
                raise SyncError("The question has no date filter NVAMP can change, and its result doesn't include these dates")
        if not result["days"]:
            raise SyncError("None of the devices in the report match an NVAMP machine" if result["unmatched"]
                            else "Metabase has no data for these dates")
    except SyncError as e:
        out.update(ok=False, error=str(e))
        log.warning("Metabase fetch of %s to %s: %s", days[0], days[-1], e)
    except Exception as e:
        out.update(ok=False, error=f"Unexpected error ({e.__class__.__name__}); see the backend logs")
        log.exception("Metabase fetch of chosen dates failed")
    if result["days"]:
        await _log_run(store, "Metabase fetch of chosen dates", result)
    out.update(finishedAt=_iso(_now()), missing=sorted(want - set(result["days"])),
               result={**result, "unmatched": result["unmatched"][:500]})
    await _put_state(store, {"running": False, "progress": None, "picked": out})


async def run(store, by: str) -> None:
    cfg = config()
    if not cfg or not await _claim(store, by, None):
        return
    result: dict = {"days": [], "machines": 0, "scans": 0, "unmatched": [], "bad": 0}
    patch: dict = {}
    try:
        today = _now().date()
        filters = date_filters(await run_in_threadpool(_fetch_card, cfg))
        done = (await store.get_doc(STATE) or {}).get("lastDay")

        if filters:
            for day in wanted_days(done, today):
                totals = await run_in_threadpool(_fetch_totals, cfg, fill_filters(filters, day))
                got = await _store(store, totals, lambda d, want=str(day): d == want)
                _add(result, got)
                await _put_state(store, {"beatAt": _iso(_now())})
                if got["days"]:
                    patch["lastDay"] = str(day)
        else:
            totals = await run_in_threadpool(_fetch_totals, cfg, [])
            _add(result, await _store(store, totals, lambda d: d < str(today)))
            if result["days"]:
                patch["lastDay"] = result["days"][-1]
        yesterday = str(today - timedelta(days=1))
        if yesterday not in result["days"]:
            if result["unmatched"] and not result["days"]:
                raise SyncError("None of the devices in the report match an NVAMP machine")
            raise SyncError(f"Metabase has no data for {yesterday} yet")
        patch.update(ok=True, error="", lastOkAt=_iso(_now()))
        await _log_run(store, "Metabase daily sync", result)
    except SyncError as e:
        patch.update(ok=False, error=str(e))
        log.warning("Metabase sync: %s", e)
    except Exception as e:  # never let one bad run stop the schedule
        patch.update(ok=False, error=f"Unexpected error ({e.__class__.__name__}); see the backend logs")
        log.exception("Metabase sync failed")
    await _put_state(store, {**patch, "running": False, "finishedAt": _iso(_now()),
                             "result": {**result, "days": result["days"][-31:], "unmatched": result["unmatched"][:500]}})


# ---------------------------------------------------------------- schedule

def due(st: dict, now: datetime) -> bool:
    start_at = run_time()
    if start_at is None or (now.hour, now.minute) < start_at:
        return False
    if (st.get("lastDay") or "") >= str(now.date() - timedelta(days=1)):
        return False
    tried = _parse(st.get("startedAt"))
    return not tried or now - tried >= RETRY


async def loop(store) -> None:
    """Checks every few minutes, so a restart or a late report only delays the day's run."""
    while True:
        try:
            if config() and due(await store.get_doc(STATE) or {}, _now()):
                await run(store, "schedule")
        except Exception:
            log.exception("Metabase schedule check failed")
        await asyncio.sleep(TICK_SECONDS)


def start(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def status(store) -> dict:
    st = await store.get_doc(STATE) or {}
    running, at = _running(st), run_time()
    return {"configured": bool(config()), "time": "%02d:%02d" % at if at else "", "running": running,
            "progress": st.get("progress") if running else None,
            **{k: st.get(k) for k in ("ok", "error", "lastDay", "lastOkAt", "finishedAt", "result", "picked")}}
