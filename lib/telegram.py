"""The Telegram network path: alert pages, desk messages, cards and the bridge's Bot API calls.

``send_message`` sends the halt / auth_error / error pages. ``api`` makes the calls it cannot:
inline keyboards, replies, reactions, chat actions, callback answers, button edits and
``getUpdates``.

INVARIANTS:
  * No research module imports this. ``tick.py`` imports it LOCALLY inside its send function
    so that ``import tick`` stays clean.
  * This is the only module that touches the Telegram network, and ``send_message`` NEVER
    raises: a send failure never changes a tick's exit code.

Telegram specifics:
  * 4096-char hard cap: ``send_message`` splits at line boundaries into pieces of ``_CHUNK``
    or less, so nothing is dropped.
  * HTML, with a per-chunk PLAINTEXT fallback when Telegram rejects the entities (400).
  * ``ok`` (callers write the dedup row on it) tracks ONLY the first chat id. A blocked
    secondary chat sets ``partial`` but does not clear ``ok``, or one dead chat would re-send
    to the healthy one on every run.

Stdlib only. ``QUIVER_TELEGRAM_DISABLE=1`` skips the actual POST (offline tests).
"""

from __future__ import annotations

import html as _html
import json
import os
import re
import urllib.error
import urllib.request

# Telegram's hard cap on a text message is 4096 chars; chunk well under it to leave headroom
# for the <b>/<code>/<pre>/<a> tags and any entity expansion we add.
_HARD_CAP = 4096
_CHUNK = _HARD_CAP - 596  # 3500; headroom for tags/entities under the hard cap

_TAG_RE = re.compile(r"<[^>]+>")


def _api_url(token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{token}/{method}"


def _recipients(chat_ids) -> list:
    """Normalize ``chat_ids`` into a clean list of stringified ids. TOTAL — never raises
    (a non-iterable scalar becomes a single id; junk elements are dropped), so the
    ``send_message`` no-raise contract holds. Order is PRESERVED: the first id is the
    dedup-gating primary (the operator's own chat, by convention)."""
    if isinstance(chat_ids, str):
        items = re.split(r"[,\s]+", chat_ids)
    elif isinstance(chat_ids, (list, tuple)):
        items = list(chat_ids)
    elif isinstance(chat_ids, int):
        items = [chat_ids]
    else:
        items = []
    out = []
    for x in items:
        s = str(x).strip() if x is not None else ""
        if s:
            out.append(s)
    return out


def resolve_env(env=None) -> tuple:
    """``(token, [chat_id, ...])`` from the environment. Chat ids come from
    ``TELEGRAM_ALERT_CHAT_IDS`` (optional, alerts only), else ``TELEGRAM_ALLOWED_CHAT_IDS``.
    Never raises."""
    e = env if env is not None else os.environ
    token = (e.get("TELEGRAM_BOT_TOKEN") or "").strip()
    raw = ((e.get("TELEGRAM_ALERT_CHAT_IDS") or "").strip()
           or (e.get("TELEGRAM_ALLOWED_CHAT_IDS") or "").strip())
    return token, _recipients(raw)


def _chunks(text: str, limit: int = _CHUNK) -> list:
    """Split ``text`` at line boundaries so an HTML tag is not cut across two messages; an
    over-long single line is hard-split as a last resort."""
    out, buf, cur = [], [], 0
    for ln in str(text or "").split("\n"):
        while len(ln) > limit:  # a single over-long line: hard-split
            out.append(ln[:limit])
            ln = ln[limit:]
        if cur + len(ln) + 1 > limit and buf:
            out.append("\n".join(buf))
            buf, cur = [], 0
        buf.append(ln)
        cur += len(ln) + 1
    if buf:
        out.append("\n".join(buf))
    return out or [text or ""]


def _strip_html(text: str) -> str:
    """Plaintext fallback: drop tags + unescape entities so a Telegram HTML parse failure
    still delivers a clean, readable message (no literal ``<b>`` / ``&amp;``)."""
    return _html.unescape(_TAG_RE.sub("", str(text or "")))


def _disabled() -> bool:
    """The offline escape hatch, gated on an EXPLICIT truthy value so a stray
    ``QUIVER_TELEGRAM_DISABLE=0/false`` can't silently mute the pager."""
    return os.environ.get("QUIVER_TELEGRAM_DISABLE", "").strip().lower() in (
        "1", "true", "yes", "on")


def post(*, token: str, chat_id: str, text: str, parse_mode: str = "HTML",
         disable_notification: bool = False, timeout: float = 10.0) -> dict:
    """POST ONE ``sendMessage`` to Telegram. BEST-EFFORT — never raises.

    ``parse_mode`` "" (falsy) omits the field → Telegram treats ``text`` as plain text.
    Returns ``{"ok": True, "id": <message id>}`` on Telegram ``ok:true``, else
    ``{"ok": False, "error": <reason>}``.
    """
    payload = {"chat_id": chat_id, "text": text,
               "disable_web_page_preview": True,
               "disable_notification": bool(disable_notification)}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        _api_url(token, "sendMessage"), data=data, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body) if body else {}
            except ValueError:
                parsed = {}
            if parsed.get("ok"):
                return {"ok": True, "id": (parsed.get("result") or {}).get("message_id", "")}
            return {"ok": False, "error": f"telegram not ok: {parsed.get('description') or body[:200]}"}
    except urllib.error.HTTPError as e:  # 4xx/5xx — capture the body for the operator
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001 — best-effort detail only
            detail = ""
        return {"ok": False, "error": f"http {e.code}: {detail or e.reason}"}
    except Exception as e:  # noqa: BLE001 — DNS/TLS/timeout/socket: NEVER raise out of here
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def api(token: str, method: str, params: dict, timeout: float = 15.0, *, opener=None) -> dict:
    """Call one Bot API method. BEST-EFFORT — never raises. Returns Telegram's answer
    (``{"ok": True, "result": ...}`` or ``{"ok": False, "error_code": n, "description": ...}``);
    a transport failure becomes ``{"ok": False, "description": <reason>}``. ``opener`` is
    the test seam: ``opener(url, data_bytes, timeout) -> (status, body_bytes)``."""
    if _disabled() and opener is None:
        return {"ok": True, "result": {"message_id": 0}, "disabled": True}
    url = _api_url((token or "").strip(), method)
    data = json.dumps(params or {}).encode("utf-8")
    try:
        if opener is not None:
            status, body = opener(url, data, timeout)
        else:
            req = urllib.request.Request(url, data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status, body = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, body = e.code, (e.read() if e.fp else b"")
        try:
            parsed = json.loads(body.decode("utf-8", "replace")) if body else {}
        except ValueError:
            parsed = {}
        if not isinstance(parsed, dict) or "ok" not in parsed:
            return {"ok": False, "error_code": status, "description": f"http {status}"}
        return parsed
    except Exception as e:  # noqa: BLE001 — DNS/TLS/timeout: never raise out of here
        return {"ok": False, "description": f"{type(e).__name__}: {e}"}


def _deliver_chunk(*, token, chat_id, chunk, parse_mode, disable_notification, timeout) -> dict:
    """Deliver one chunk to one chat: try HTML, then fall back to plain text on ANY failure
    so a stray entity never loses the message. Returns the winning ``post`` result + how."""
    res = post(token=token, chat_id=chat_id, text=chunk, parse_mode=parse_mode,
               disable_notification=disable_notification, timeout=timeout)
    if res.get("ok") or not parse_mode:
        return {**res, "via": parse_mode or "plain"}
    fb = post(token=token, chat_id=chat_id, text=_strip_html(chunk), parse_mode="",
              disable_notification=disable_notification, timeout=timeout)
    return {**fb, "via": "plain_fallback", "html_error": res.get("error")}


def send_message(*, token: str, chat_ids, text: str, parse_mode: str = "HTML",
                 disable_notification: bool = False, timeout: float = 10.0) -> dict:
    """Send an alert to Telegram. BEST-EFFORT — never raises.

    Chunks ``text`` to ≤``_CHUNK`` and POSTs every chunk to every chat id (HTML, plaintext
    fallback per chunk). Missing token / no chat ids short-circuit to ``{"ok": False, ...}``.

    ``ok`` is the DEDUP-GATING flag: True iff the PRIMARY (first) chat id received ALL its
    chunks. A failure on a SECONDARY chat sets ``partial`` but does NOT flip ``ok`` — so one
    blocked extra chat can't keep the notifications row unwritten and re-spam the primary.
    Returns ``{ok, partial, sent, chunks, results:[...], error?}``.
    """
    token = (token or "").strip()
    recips = _recipients(chat_ids)
    if not token:
        return {"ok": False, "partial": False, "sent": 0,
                "error": "telegram_unconfigured: no TELEGRAM_BOT_TOKEN"}
    if not recips:
        return {"ok": False, "partial": False, "sent": 0,
                "error": "telegram_unconfigured: no chat ids"}

    chunks = _chunks(text, _CHUNK)

    # Offline hatch for tests: build everything, send nothing. ok=True so the dedup row is
    # still written.
    if _disabled():
        return {"ok": True, "partial": False, "disabled": True, "sent": 0,
                "chunks": len(chunks), "chat_ids": recips}

    results = []
    delivered = 0
    for idx, chat_id in enumerate(recips):
        chat_ok = True
        chunk_results = []
        for chunk in chunks:
            r = _deliver_chunk(token=token, chat_id=chat_id, chunk=chunk, parse_mode=parse_mode,
                               disable_notification=disable_notification, timeout=timeout)
            chunk_results.append(r)
            if r.get("ok"):
                delivered += 1
            else:
                chat_ok = False
        results.append({"chat_id": chat_id, "ok": chat_ok, "primary": idx == 0,
                        "chunks": chunk_results})

    primary_ok = bool(results and results[0]["ok"])
    partial = any(not r["ok"] for r in results[1:])  # a SECONDARY chat failed
    out = {"ok": primary_ok, "partial": partial, "sent": delivered,
           "chunks": len(chunks), "results": results}
    if not primary_ok:
        # Surface the primary's first error so the caller can log something actionable.
        first_bad = next((c for c in results[0]["chunks"] if not c.get("ok")), {}) if results else {}
        out["error"] = first_bad.get("error") or "primary chat delivery failed"
    return out
