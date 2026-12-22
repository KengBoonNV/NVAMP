"""Daily DWS report from Metabase.

Runs one saved Metabase question over Metabase's REST API and stores the totals per machine and day
in `opsdw`, exactly as Performance reports -> Import daily report does with a downloaded file.
(REST with an API key rather than Metabase's MCP server: MCP needs a person to sign in through a
browser, and returns at most 2,000 rows per page.)

Settings (all three needed; without them nothing runs):
    NVAMP_METABASE_URL      https://metabase.example.com
    NVAMP_METABASE_API_KEY  secret; its Metabase group only needs to view that question
    NVAMP_METABASE_CARD     the question's number, from its address: /question/<number>-name
    NVAMP_METABASE_TIME     optional, HH:MM Singapore time (UTC+8, same as MY and PH); default 09:00

The question may be either report NVAMP already reads: one row per scan (Device, Raw Weight, ...) or
the dim / weigh default summary (Device, Date, total_scans_by_device, weight_default, dim_default).
If it has date filters they are set to the day wanted, and missed days are caught up. If it has none
it runs as saved, and every finished day in the result is stored; today is always left out because it
isn't complete yet.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool

log = logging.getLogger("nvamp.metabase")

TZ = timezone(timedelta(hours=8))
STATE = "sync/metabase"
CATCH_UP_DAYS = 7
RETRY = timedelta(hours=1)
ROW_CAP = 1_048_575               # Metabase cuts downloads off here without saying so
STALE = timedelta(minutes=30)      # a run this old was cut off by a restart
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


def run_time() -> tuple[int, int]:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (os.getenv("NVAMP_METABASE_TIME") or "").strip())
    return (int(m[1]), int(m[2])) if m else (9, 0)


# ---------------------------------------------------------------- Metabase

def _request(cfg: dict, method: str, path: str, body: dict | None = None):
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
        why = {401: "Metabase refused the API key", 403: "The API key's group may not view this question",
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


def _fetch_totals(cfg: dict, params: list[dict]) -> dict:
    """Run the question and total it while it streams, so a 50 MB day is never held in memory."""
    import http.client
    conn, r = _request(cfg, "POST", f"/api/card/{cfg['card']}/query/csv", {"parameters": params, "format_rows": False})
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


async def _claim(store, by: str) -> bool:
    """Mark the run as started. With several replicas the last writer wins and the others stand down."""
    st = await store.get_doc(STATE) or {}
    began = _parse(st.get("startedAt"))
    if st.get("running") and began and _now() - began < STALE:
        return False
    token = secrets.token_hex(8)
    await _put_state(store, {"running": True, "startedAt": _iso(_now()), "by": by, "token": token})
    await asyncio.sleep(1)
    return (await store.get_doc(STATE) or {}).get("token") == token


async def run(store, by: str) -> None:
    cfg = config()
    if not cfg or not await _claim(store, by):
        return
    result: dict = {"days": [], "machines": 0, "scans": 0, "unmatched": [], "bad": 0}
    patch: dict = {}
    try:
        today = _now().date()
        filters = date_filters(await run_in_threadpool(_fetch_card, cfg))
        done = (await store.get_doc(STATE) or {}).get("lastDay")

        def add(got):
            result["days"] = sorted({*result["days"], *got["days"]})
            result["unmatched"] = sorted({*result["unmatched"], *got["unmatched"]})
            result["machines"] = max(result["machines"], got["machines"])
            result["scans"] += got["scans"]
            result["bad"] += got["bad"]

        if filters:
            for day in wanted_days(done, today):
                totals = await run_in_threadpool(_fetch_totals, cfg, fill_filters(filters, day))
                got = await _store(store, totals, lambda d, want=str(day): d == want)
                add(got)
                if got["days"]:
                    patch["lastDay"] = str(day)
        else:
            totals = await run_in_threadpool(_fetch_totals, cfg, [])
            add(await _store(store, totals, lambda d: d < str(today)))
            if result["days"]:
                patch["lastDay"] = result["days"][-1]
        yesterday = str(today - timedelta(days=1))
        if yesterday not in result["days"]:
            if result["unmatched"] and not result["days"]:
                raise SyncError("None of the devices in the report match an NVAMP machine")
            raise SyncError(f"Metabase has no data for {yesterday} yet")
        patch.update(ok=True, error="", lastOkAt=_iso(_now()))
        await store.set_doc(f"syslog/{_now():%Y-%m-%d-%H%M%S}-metabase", {"t": _iso(_now()), "msg": (
            f"Metabase daily sync: {result['scans']:,} DWS scans for {result['machines']} machine(s), "
            f"{', '.join(result['days'][-CATCH_UP_DAYS:])}."
            + (f" Not matched to a machine: {', '.join(result['unmatched'][:20])}." if result["unmatched"] else ""))}, "metabase-sync")
    except SyncError as e:
        patch.update(ok=False, error=str(e))
        log.warning("Metabase sync: %s", e)
    except Exception as e:  # never let one bad run stop the schedule
        patch.update(ok=False, error=f"Unexpected error ({e.__class__.__name__}); see the backend logs")
        log.exception("Metabase sync failed")
    await _put_state(store, {**patch, "running": False, "finishedAt": _iso(_now()),
                             "result": {**result, "days": result["days"][-31:], "unmatched": result["unmatched"][:50]}})


# ---------------------------------------------------------------- schedule

def due(st: dict, now: datetime) -> bool:
    if (now.hour, now.minute) < run_time():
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
    began = _parse(st.get("startedAt"))
    running = bool(st.get("running") and began and _now() - began < STALE)
    return {"configured": bool(config()), "time": "%02d:%02d" % run_time(), "running": running,
            **{k: st.get(k) for k in ("ok", "error", "lastDay", "lastOkAt", "finishedAt", "result")}}
