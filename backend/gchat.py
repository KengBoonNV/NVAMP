"""Google Chat alerts for support tickets.

Each Google Chat space that should hear about tickets gets an incoming webhook (Space name ->
Apps & integrations -> Webhooks). Its URL goes in the NVAMP_GCHAT_WEBHOOKS secret:

    NVAMP_GCHAT_WEBHOOKS=SG=https://chat.googleapis.com/v1/spaces/AAA/messages?key=...&token=...
                         MY=https://chat.googleapis.com/v1/spaces/BBB/messages?key=...&token=...
                         SG/PDS=https://...   (one hub: wins over its country)
                         *=https://...        (every country without its own space)

Entries are separated by spaces, commas or new lines; a bare URL is the same as "*=URL".

A new ticket posts a message with a link to the phone page (/ticket?t=<id>) where a technician
acknowledges it. Later changes (acknowledged, work order opened, fixed, closed, another report)
reply in the same thread, keyed on the ticket id. Sending never blocks or fails a save: it runs in
the background and failures are only logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.concurrency import run_in_threadpool

log = logging.getLogger("nvamp.gchat")
_TASKS: set[asyncio.Task] = set()
_WARNED: set[str] = set()

STATE = {"Down": "🔴 Down", "Degraded": "🟠 Running with issues", "Running": "🟢 Running, something isn't right"}
TICKET_PATH = re.compile(r"^tickets/[^/]+$")
WO_PATH = re.compile(r"^workorders/[^/]+$")


def _webhooks() -> dict[str, str]:
    out: dict[str, str] = {}
    for tok in re.split(r"[\s,]+", os.getenv("NVAMP_GCHAT_WEBHOOKS", "").strip()):
        if not tok:
            continue
        key, url = "*", tok
        if not tok.lower().startswith("https://") and "=" in tok:
            key, url = tok.split("=", 1)
        u = urlsplit(url)
        # Only Google Chat's own webhook endpoint: the secret can't make the server call anywhere else.
        if u.scheme != "https" or u.hostname != "chat.googleapis.com" or not u.path.startswith("/v1/spaces/"):
            if key not in _WARNED:
                _WARNED.add(key)
                log.warning("NVAMP_GCHAT_WEBHOOKS: ignoring the entry for %s: it isn't a Google Chat webhook URL", key)
            continue
        out[key.strip().upper()] = url
    return out


def enabled() -> bool:
    return bool(_webhooks())


def _pick(country: str | None, site: str | None) -> str | None:
    hooks = _webhooks()
    c, s = (country or "").upper(), (site or "").upper()
    return hooks.get(f"{c}/{s}") or hooks.get(c) or hooks.get("*")


def _post(url: str, thread: str, msg) -> int:
    """msg is plain text, or a full message body (text + cardsV2)."""
    import http.client
    u = urlsplit(url)
    q = dict(parse_qsl(u.query))
    q.update({"threadKey": thread, "messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"})
    conn = http.client.HTTPSConnection("chat.googleapis.com", timeout=15)
    try:
        conn.request("POST", u.path + "?" + urlencode(q), body=json.dumps(msg if isinstance(msg, dict) else {"text": msg}).encode(),
                     headers={"Content-Type": "application/json; charset=UTF-8", "User-Agent": "nvamp-alerts"})
        r = conn.getresponse()
        r.read(2000)
        return r.status
    finally:
        conn.close()


def _esc(s: Any) -> str:
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _first_line(s: Any, n: int = 160) -> str:
    s = str(s or "").strip().splitlines()[0] if str(s or "").strip() else ""
    return s if len(s) <= n else s[: n - 1] + "…"


async def _send(store, tid: str, t: dict, text_for, base_url: str) -> None:
    try:
        url = _pick(t.get("country"), t.get("site"))
        if not url:
            return
        mid = t.get("woMachine") or t.get("machineId") or ""
        m = (await store.get_doc("machines/" + mid)) if mid else None
        name = (m or {}).get("name") or mid
        c = (((await store.get_doc("settings/app")) or {}).get("countries") or {}).get(t.get("country") or "")
        c = c if isinstance(c, dict) else {}
        t = dict(t, countryName=c.get("name") or t.get("country"), utc=c.get("utc", 8), machine=dict(m or {}, id=mid))
        link = f"{base_url.rstrip('/')}/ticket?t={tid}"
        text = text_for(name, link, t)
        if not text:
            return
        status = await run_in_threadpool(_post, url, tid, text)
        if status >= 300:
            log.warning("Google Chat answered HTTP %s for %s", status, tid)
    except Exception as e:  # network, DNS, timeout: never break a save
        log.warning("Google Chat alert for %s failed: %s", tid, e.__class__.__name__)


PRIORITY = {"Down": "Critical", "Degraded": "High"}
STATE_TXT = {"Down": "🔴 Down / stopped", "Degraded": "🟠 Running with issues", "Running": "🟢 Running, something isn't right"}


def _when(iso: Any, utc: Any) -> str:
    import datetime as dt
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")) + dt.timedelta(hours=float(utc or 8))
        return d.strftime("%d %b %Y, %H:%M") + f" (UTC{float(utc or 8):+g})"
    except Exception:
        return str(iso or "")


def _new_ticket_card(tid: str, name: str, link: str, t: dict) -> dict:
    """The new-ticket alert: one card with everything a technician needs, plus a short text
    line that phones show in the notification."""
    m = t.get("machine") or {}
    mod = t.get("module")
    if mod:
        from integrations import _flat_modules
        hit = next((x for x in _flat_modules(m.get("components")) if x["code"] == mod), None)
        mod_txt = mod + (f" · {hit['name']}" if hit and hit["name"] != mod else "")
    else:
        mod_txt = "Whole machine (no module picked)"
    desc = str(t.get("desc") or "").strip()
    photos = len(t.get("photos") or [])
    red = lambda x: f'<font color="#d93025">{x}</font>'
    row = lambda icon, label, val: f"{icon} <b><u>{label}</u>:</b> {val}"
    lines = [
        row("🎫", "Ticket", f"<b>{_esc(tid)}</b>"),
        row("👤", "Reporter", _esc(t.get("raisedName") or t.get("raisedBy"))),
        row("🔢", "Priority", (red if t.get("state") == "Down" else str)(PRIORITY.get(t.get("state"), "Medium"))),
        row("⚙️", "Machine status", _esc(STATE_TXT.get(t.get("state"), t.get("state")))),
        row("🏴", "Location", _esc(" · ".join(x for x in [t.get("site"), m.get("operation"), t.get("countryName")] if x))),
        row("🏭", "Machine", f"{_esc(name)} <i>({_esc(m.get('id'))})</i>"),
        row("🧩", "Component", _esc(mod_txt)),
    ]
    if t.get("errCode"):
        lines.append(row("⚠️", "Error code / alarm", _esc(t.get("errCode"))))
    lines.append(row("🕒", "Raised", _esc(_when(t.get("at"), t.get("utc")))))
    first, _, rest = desc.partition("\n")
    summary = _esc(first.strip()) or "<i>Left empty by the person who raised it</i>"
    body = _esc(rest.strip()).replace("\n", "<br>") if rest.strip() else "<i>No further details given</i>"
    extra = [f"📷 {photos} photo{'s' if photos != 1 else ''} attached: open the ticket to see them"] if photos else []
    head = f"❗ New ticket {tid} · {name} · {STATE_TXT.get(t.get('state'), t.get('state'))}"
    return {
        "text": head,
        "cardsV2": [{"cardId": "t-" + tid, "card": {
            "header": {"title": f"❗ New ticket has been filed ❗", "subtitle": f"{tid} · {name} · {t.get('site') or ''}"},
            "sections": [
                {"widgets": [{"textParagraph": {"text": "<br>".join(lines)}}]},
                {"widgets": [{"textParagraph": {"text": f"🧐 <b><u>Summary</u>:</b><br>{summary}"}},
                             {"textParagraph": {"text": f"🧐 <b><u>Description</u>:</b><br>{body}"}}]
                 + [{"textParagraph": {"text": e}} for e in extra]},
                {"widgets": [{"buttonList": {"buttons": [{"text": "👉 Open the ticket to acknowledge it",
                                                          "onClick": {"openLink": {"url": link}}}]}}]},
            ]}}],
    }


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def ticket_changed(store, path: str, before: dict | None, after: dict | None, base_url: str) -> None:
    """Call after a ticket document is written. Posts the new ticket, or replies with what changed."""
    if not after or not TICKET_PATH.match(path) or not enabled():
        return
    tid = path.split("/", 1)[1]
    b = before or {}
    msgs = []
    if not before:
        def new(name, link, t):
            return _new_ticket_card(tid, name, link, t)
        msgs.append(new)
    else:
        ack, wo = after.get("ack") or {}, after.get("woId")
        if ack and not b.get("ack"):
            msgs.append(lambda name, link, t: f"✋ *Acknowledged* by {_esc(ack.get('name') or ack.get('by'))}"
                        + (f" · work order {_esc(ack.get('woId') or wo)}" if (ack.get("woId") or wo) else ""))
        elif wo and not b.get("woId") and after.get("status") in ("Accepted", "Merged"):
            msgs.append(lambda name, link, t: f"🛠️ Work order {_esc(wo)} "
                        + ("opened" if after.get("status") == "Accepted" else "(existing) now covers this ticket"))
        st, bst = after.get("status"), b.get("status")
        if st != bst and st == "Rejected":
            msgs.append(lambda name, link, t: "Closed: *not a machine fault*")
        if st != bst and st == "Closed":
            msgs.append(lambda name, link, t: "Ticket closed")
        if len(after.get("reports") or []) > len(b.get("reports") or []):
            r = (after.get("reports") or [])[-1] or {}
            msgs.append(lambda name, link, t: f"➕ Another report from {_esc(r.get('name') or r.get('by'))}: "
                        f"{STATE.get(r.get('state'), '')} _{_esc(_first_line(r.get('desc')))}_\n<{link}|Open the ticket>")
    for fn in msgs:
        _spawn(_send(store, tid, after, fn, base_url))


def workorder_changed(store, path: str, before: dict | None, after: dict | None, base_url: str) -> None:
    """A completed work order replies "Fixed" in the thread of each ticket it came from."""
    if not after or not WO_PATH.match(path) or not enabled():
        return
    if after.get("status") != "Completed" or (before or {}).get("status") == "Completed":
        return
    wid = path.split("/", 1)[1]
    tids = list(dict.fromkeys([x for x in (after.get("tickets") or []) + [after.get("ticketId")] if x]))

    async def run():
        for tid in tids:
            t = await store.get_doc("tickets/" + tid)
            if t:
                await _send(store, tid, t, lambda name, link, t: f"✅ *Fixed*: work order {_esc(wid)} completed", base_url)
    if tids:
        _spawn(run())
