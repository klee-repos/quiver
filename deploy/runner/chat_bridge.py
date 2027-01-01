#!/usr/bin/env python3
"""The desk chat bridge: the owner's Telegram chat on the telegrammar library.

``quiver-chat.service`` runs this always. It is the only process that polls the bot token.
telegrammar (``Chat``) owns the long poll, the turns (one ``claude -p`` per turn, the desk
tools over MCP), the bubbles, the reactions and the taps. This file holds the desk's part:
``DeskTools``, the hooks, and the shared builder of ``run`` and ``ask``. The walls:
  1. The unit hides the Robinhood config and /etc/quiver at the kernel level.
  2. The desk agent has typed tools and web search. No shell, no file tool, no broker tool.
     The runtime proves the tool list at the start of each turn.
  3. ``scrub_process_env`` removes every secret from ``os.environ`` before the first model
     process starts; the Telegram token lives in ``Secrets`` and ``Config`` only.
  4. A message counts only from a private chat whose id is an owner id; a tap counts only
     from an owner ``from.id``, on a message in that chat (telegrammar ``authorised`` and
     ``tap_authorised``).
  5. A tap runs ``lib/desk/approvals.handle_tap`` and a typed decision runs
     ``approvals.handle_words``. They are the only code that approves. No tool reaches them;
     ``approve_card`` only names a card and an owner message of the turn.

Intake is at-least-once (telegrammar ``intake="at_least_once"``): each owner text is stored
in chat.db before the update offset moves, and the stored rows are the turn input. A crash
runs a text once more after the restart; a duplicate update is dropped. Each owner text is
also mirrored to the ledger ``chat_messages`` table (``on_message``), and a turn marks its
rows ``delivered_to_session=1`` when it ends (``after_reply``).

The agenda (``lib/desk/agenda.py``): background work waits on the agenda, and
the bridge brings up one item at a time. When no owner text waits, ``next_turn`` opens the
next item if the owner is free, and the desk turn gets a ``<bring_up>`` block. The desk
tells the owner about it; then the bridge sends the item's cards. The next item comes up
only after the owner deals with the open one.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from telegrammar import Chat, Config, Lines, NextTurn, Toolbox, command, trace  # noqa: E402
from telegrammar.tools import Refuse, ToolDef  # noqa: E402

from lib import errlog  # noqa: E402
from lib.desk.outbox import render_model_text  # noqa: E402

LONG_POLL_SEC = 5           # the getUpdates wait (Config.poll_s); the agenda is checked after each poll
TURN_TIMEOUT_S = 600
RELEASE_EVERY_S = 5          # held-order release and broker watch, also during a turn
OFFLINE_TAP_S = 60          # a tap after this long with no good poll is stale (Config.tap_stale_s)
BACKLOG_S = 86400           # a stored owner text older than this does not run after a restart
STALE_S = 86400             # a text that waited longer than this while the chat was away does not run
BROKER_WATCH_S = 180
AGENDA_AFTER_TAP_S = 4      # a tap closed the open item: the next one waits this long
AGENDA_QUIET_S = 120        # after the owner's message and the desk's reply: no new item for this long
AGENDA_PREEMPT_S = 20 * 60  # a `now` item takes over an unanswered `next` item after this long
AGENDA_CARD_HOLD_S = 15 * 60  # a fresh card in the chat (a requote, a follow-up) holds the line this long
AGENDA_FOLLOW_UP_S = 30 * 60  # a Confirm whose trade waits on a snapshot holds the line this long
STOP_HOLD_H = 1             # /stop during an agenda turn holds the agenda this many hours
# The chat_messages source of an agenda item that the bridge sends as plain text.
_ITEM_SOURCE = {"report": "analyst", "failure": "analyst", "drift": "monitor", "brief": "brief"}
# The desk tools of the chat: every desk tool but `say` and `react` (library bubbles and
# reactions replace them).
_DROPPED = ("say", "react")
# Desk tools outside tools.READ_TOOLS that write nothing. A turn that ran any other
# non-read tool is not run again after it stops.
_READ_ONLY = ("plan_trade",)

OFFLINE = "I was offline when you tapped. Tap again."
ROTATE = "My Claude login stopped working. Rotate CLAUDE_CODE_OAUTH_TOKEN (see docs/DEPLOY.md)."
TOO_LONG = "That took too long, so I stopped. Ask again, or ask me for a deep-dive."
STOP_OWNER = "Stopped."
STOP_AGENDA = f"Stopped. I'll hold the rest of the list for {STOP_HOLD_H} hour."
STOP_IDLE = "Nothing is running."
CLEARED = "Started a fresh conversation. The research memory and our chat log stay."
HELP = ("I'm your desk. Ask me about the book, a company, a filing, or a trade. "
        "Nothing trades unless you approve it: tap Approve or say yes. /status, /clear, /stop.")
NOT_AUTHORIZED = "Not authorized. Your chat id is {chat_id}."

_to_telegram_html = render_model_text


def _esc(text) -> str:
    """Escape ``<`` and ``>`` in embedded text, so quoted text cannot forge a tag."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def classify_error(text: str) -> str:
    """``auth``, ``limit`` or ``other`` for an error text."""
    low = str(text or "").lower()
    if any(m in low for m in ("spend limit", "usage limit", "rate limit", "limit reached", "credit balance")):
        return "limit"
    if any(m in low for m in ("authenticat", "oauth", "401", "invalid api key", "invalid x-api-key", "expired")):
        return "auth"
    return "other"


def _tg_api(token, method, params):
    from lib import telegram
    return telegram.api(token, method, params, timeout=20)


def _dry_transport(log):
    """The ask path's outbox transport: it sends nothing to Telegram."""
    def send(method, params):
        log({"event": "dry_send", "method": method, "text": str((params or {}).get("text", ""))[:300]})
        return {"ok": True, "result": {"message_id": None}}
    return send


class DeskTools(Toolbox):
    """The desk's tools and hooks for telegrammar. Each desk tool keeps its schema and its
    handler in ``lib/desk/tools.py``; this class only wraps them. It lives here, in the one
    file that may import ``lib.desk.approvals``."""

    memory_tools = True

    def __init__(self, *, runtime, secrets, led=None, transport=None, box=None, page=None, log_path=None,
                 lines: Lines | None = None, deny_tools: bool = False, dry: bool = False, read_reply=None):
        super().__init__()
        from lib.desk import agent, outbox
        from lib.desk import tools as dtools
        from lib.ledger import Ledger
        self.runtime = runtime
        self.read_reply = read_reply
        self.secrets = secrets
        self.led = led or Ledger(runtime.ledger_db)
        self.owner_ids = set(secrets.owner_ids)
        self.chat_id = (secrets.owner_ids or [""])[0]
        self.page = page
        self.log_path = Path(log_path or Path(runtime.root) / "logs" / "desk" / "bridge.log")
        self.lines = lines
        self.deny_tools = deny_tools   # the healthcheck: every tool call is refused
        self.dry = dry                 # the ask path: no Telegram send, no agenda, no ledger marks
        if transport is None:
            transport = _dry_transport(self.log) if dry else functools.partial(_tg_api, secrets.telegram_bot_token)
        self.transport = transport
        self.box = box or outbox.Outbox(self.led, transport=self.transport, chat_id=self.chat_id)
        self.ts = agent.TurnState()
        self.ts.approver = self.approve_by_words
        self.ctx = dtools.ToolContext.build(role="desk", runtime=runtime, secrets=secrets, turn=self.ts,
                                            led=self.led, transport=self.transport, box=self.box,
                                            render=_to_telegram_html)
        self._lock = threading.Lock()
        self.cards_sending = set()         # proposal ids whose card is being sent now
        self.released = set()              # held execute jobs whose send time came (one wake each)
        self.watches = []                  # (proposal id, wall time due): the broker watch
        self.last_owner_at = None          # wall seconds of the owner's last message
        self.last_owner_wall = None        # the UTC time of the owner's last message or tap
        self._update_ids = []              # the desk_updates rows that this turn's context read
        for name in dtools.role_tool_names("desk"):
            if name in _DROPPED:
                continue
            desc, schema = dtools.SPECS[name]
            method = f"_desk_{name}"
            setattr(self, method, self._caller(name))
            self._defs[name] = ToolDef(name, method, desc, schema, False, None, None)

    # --- plumbing -----------------------------------------------------------------
    def log(self, obj):
        line = json.dumps({"at": datetime.now(timezone.utc).isoformat(), **obj}, default=str)
        print(line, flush=True)
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def state(self, key, default=None):
        from lib.desk import store
        with self.led.connect() as c:
            return store.get_state(c, key, default)

    def set_state(self, key, value):
        from lib.desk import store
        with self.led.connect() as c:
            store.set_state(c, key, value)

    def send_text(self, text, *, source="system"):
        return self.box.send(text, source=source)

    def _caller(self, name):
        return lambda **args: self._desk_call(name, args)

    def _desk_call(self, name, args):
        """One desk tool call, on the chat's tool thread. A refused call is the tool's error."""
        from lib.desk import tools as dtools
        if self.deny_tools:
            raise Refuse("this check allows no tool")
        res = dtools.call(self.ctx, name, args)
        text = "".join(str(b.get("text") or "") for b in res.get("content") or [] if isinstance(b, dict))
        if res.get("is_error"):
            raise Refuse(text)
        if name not in _READ_ONLY and name not in dtools.READ_TOOLS:
            # A desk tool wrote: a stopped turn must not run again after a restart.
            self.acted(None, f"Before that stopped, I ran {name.replace('_', ' ')}.")
        try:
            return json.loads(text)
        except ValueError:
            return text

    # --- intake -------------------------------------------------------------------
    def _mirror_owner(self, msg):
        """Store the owner text in ledger ``chat_messages``. Returns (fresh, delivered)."""
        from lib.desk import store
        created = datetime.fromtimestamp(float(msg.date or self.wall()), tz=timezone.utc)
        with self.led.connect() as c:
            fresh = store.insert_owner_message(c, chat_id=msg.chat_id, tg_message_id=int(msg.message_id),
                                               text=msg.text, created_at=store.iso(created))
            row = c.execute("SELECT delivered_to_session FROM chat_messages WHERE role='owner' AND chat_id=? "
                            "AND tg_message_id=?", (str(msg.chat_id), int(msg.message_id))).fetchone()
        return fresh, (row[0] if row else 0)

    def _owner_act(self):
        from lib.desk import store
        self.last_owner_at = self.wall()
        self.last_owner_wall = store.now_iso()

    def on_message(self, msg) -> bool:
        """An owner text before any turn: mirror it, then a typed decision on a card. True
        (no turn) for a message that is only the decision."""
        if self.dry or msg.message_id is None:
            return False
        fresh, delivered = self._mirror_owner(msg)
        self._owner_act()
        if not fresh:
            # Already stored: a delivered row needs no turn; an undelivered one runs.
            return bool(delivered)
        return self.decide_words(msg)

    def _command_row(self, msg):
        """A command is stored and needs no turn (``delivered_to_session=1``)."""
        if self.dry or msg.message_id is None:
            return
        self._mirror_owner(msg)
        self._owner_act()
        with self.led.connect() as c:
            c.execute("UPDATE chat_messages SET delivered_to_session=1 WHERE chat_id=? AND tg_message_id=?",
                      (str(msg.chat_id), int(msg.message_id)))

    # --- commands ------------------------------------------------------------------
    @command("status", "the desk, the agenda and the broker")
    def cmd_status(self, args, msg):
        self._command_row(msg)
        return self.status_text()

    def _clear(self, msg):
        self._command_row(msg)
        if self.memory is not None:
            # Fresh conversation: only the chat.db history goes (memories, the ledger chat log
            # and research stay). telegrammar has no public call for it.
            self.memory._db().execute("DELETE FROM messages")
        return CLEARED

    @command("clear", "start a fresh conversation")
    def cmd_clear(self, args, msg):
        return self._clear(msg)

    @command("reset", "start a fresh conversation")
    def cmd_reset(self, args, msg):
        return self._clear(msg)

    @command("new", "start a fresh conversation")
    def cmd_new(self, args, msg):
        return self._clear(msg)

    @command("start", "what I do")
    def cmd_start(self, args, msg):
        self._command_row(msg)
        return HELP

    @command("help", "what I do")
    def cmd_help(self, args, msg):
        self._command_row(msg)
        return HELP

    def status_text(self) -> str:
        from lib import market
        from lib.desk import agenda, store
        with self.led.connect() as c:
            snap = c.execute("SELECT captured_at FROM broker_snapshots ORDER BY id DESC LIMIT 1").fetchone()
            pending = c.execute("SELECT COUNT(*) FROM proposals WHERE state='pending'").fetchone()[0]
            held = c.execute("SELECT proposal_id, not_before FROM broker_jobs WHERE kind='execute' AND "
                             "status='queued' AND not_before > ? ORDER BY not_before, id",
                             (store.now_iso(),)).fetchall()
            last_run = store.get_state(c, "monitor_last_run")
            job = c.execute("SELECT status, error, finished_at FROM broker_jobs WHERE kind='snapshot' AND status IN "
                            "('done','failed') ORDER BY id DESC LIMIT 1").fetchone()
            ag = agenda.counts(c)
        halted = self.led.is_halted(market.trading_day_et())
        age = store.age_seconds(snap[0]) if snap else None
        parts = [f"Snapshot: {round(age / 60)} min old." if age is not None else "Snapshot: none yet.",
                 f"Pending proposals: {pending}.",
                 *[f"Approved #{h[0]} goes at {market.fmt_when_et(store.parse_ts(h[1]))}." for h in held],
                 f"Agenda: {ag['open']} open, {ag['waiting']} waiting, {ag['fyi']} fyi.",
                 f"Last monitor run: {last_run}." if last_run else "Last monitor run: none yet.",
                 "Trading is halted today." if halted else "Trading is not halted.",
                 ("Robinhood login: expired, run ./deploy/gcp/rh-reauth.sh." if job and job[0] == "failed"
                  and "auth" in str(job[1] or "") else "Robinhood login: OK as of the last snapshot." if job
                  else "Robinhood login: no snapshot job yet.")]
        return " ".join(parts)

    # --- the turn input -------------------------------------------------------------
    def desk_updates(self):
        with self.led.connect() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM chat_messages WHERE role='desk' AND source != 'chat' AND delivered_to_session=0 "
                "ORDER BY id").fetchall()]

    @staticmethod
    def _clock(ts):
        from lib import market
        from lib.desk import store
        dt = store.parse_ts(ts)
        return market.fmt_et(dt) + " ET" if dt else ""

    def blocks(self, updates, item=None) -> list:
        """The desk's context lines: desk_updates, owner_rules, lessons, the agenda, and
        (``item``) the bring_up block. Every embedded text is escaped."""
        from lib.desk import agenda, learning, store
        parts = []
        if updates:
            since = updates[0]["created_at"]
            parts.append(f'<desk_updates since="{since}">')
            for u in updates:
                # One row is one line: a newline in a model text cannot forge a second row.
                one_line = " / ".join(x.strip() for x in str(u["text"] or "").splitlines() if x.strip())
                parts.append(f"[{self._clock(u['created_at'])} · {u['source']}] {_esc(one_line)}")
            parts.append("</desk_updates>")
        now = store.now_iso()
        with self.led.connect() as c:
            agenda.refresh(c, now)
            lines = agenda.block_lines(agenda.view(c, now))
            rules = learning.rule_lines(learning.active_rules(c))
            lessons = learning.lesson_lines(learning.lessons_for(c, scope="desk", limit=learning.DESK_LESSONS))
        # The owner's rules and the desk's lessons come in every turn.
        if rules:
            parts.append("<owner_rules>")
            parts.extend(_esc(x) for x in rules)
            parts.append("</owner_rules>")
        if lessons:
            parts.append("<lessons>")
            parts.extend(_esc(x) for x in lessons)
            parts.append("</lessons>")
        if lines:
            parts.append("<agenda>")
            parts.extend(_esc(x) for x in lines)
            parts.append("</agenda>")
        if item:
            parts.extend(self.bring_up_lines(item))
        return parts

    def bring_up_lines(self, item) -> list:
        from lib.desk import agenda
        with self.led.connect() as c:
            cards = agenda.card_facts(c, item)
        out = [f'<bring_up item="{item["id"]}" priority="{agenda.PRIORITY_TEXT.get(item["priority"])}" '
               f'kind="{item["kind"]}" ticker="{_esc(item.get("ticker") or "")}" '
               f'ready="{self._clock(item["created_at"])}">',
               f"title: {_esc(item['title'])}", "report:", _esc(item.get("body") or "(none)")]
        for x in cards:
            out.append(f"card #{x['id']}: {x['kind']}, {_esc(x['what'])}, {x['state']}, "
                       f"{'in the chat' if x['in_chat'] else 'the bridge sends it after your messages'}, "
                       f"open until {x['open_until']}")
        out.append("</bring_up>")
        return out

    def context(self) -> list:
        """The start of each turn: fill the desk tools' TurnState, then the context lines."""
        from lib.desk import store
        t = self.turn
        if self.lines is not None:
            # The stop line of this turn: an agenda turn also holds the agenda.
            self.lines.stop_done = STOP_AGENDA if t.proactive else STOP_OWNER
        owner_ids = [int(m) for m in t.msg_ids if m is not None]
        self.ts.start(chat_id=self.chat_id, owner_message_ids=owner_ids, started_at=store.now_iso())
        # The cards and Python notes a tool makes wait in ``ts.after`` for ``after_reply``.
        self.ts.hold_cards = True
        if self.deny_tools:
            self._update_ids = []
            return []
        updates = self.desk_updates()
        self._update_ids = [u["id"] for u in updates]
        return self.blocks(updates)

    # --- the agenda ----------------------------------------------------------------
    def next_turn(self):
        if self.dry:
            return None
        item = self.agenda_next()
        if item is None:
            return None
        self.log({"event": "agenda_open", "item": item["id"]})
        return NextTurn("\n".join(self.bring_up_lines(item)), token=item)

    def agenda_next(self):
        """Open the next agenda item when the owner is free, else None. The owner is
        free when no tap is in progress, no hold is set, no trade of a tap is still at the
        broker, and the owner's last act is old enough: ``AGENDA_AFTER_TAP_S`` after a tap,
        ``AGENDA_QUIET_S`` after a message and the desk's reply. With no item open, a fresh
        card in the chat (``AGENDA_CARD_HOLD_S``) or a Confirm whose trade waits on a snapshot
        (``AGENDA_FOLLOW_UP_S``) also holds the line. With an item open, only a ``now`` item
        may come up, after ``AGENDA_PREEMPT_S`` with no owner act since the open one came up."""
        from lib.desk import agenda, store
        if self.stopping() or self.taps_busy():
            return None
        t = self.wall()
        msg_ref = max([x for x in (self.last_owner_at, self.last_owner_turn_end) if x is not None], default=None)
        if self.last_tap_at is not None and (msg_ref is None or self.last_tap_at >= msg_ref):
            if t - self.last_tap_at < AGENDA_AFTER_TAP_S:
                return None
        elif msg_ref is not None and t - msg_ref < AGENDA_QUIET_S:
            return None
        now_dt = store.utc_now()
        now = store.iso(now_dt)
        with self.led.connect() as c:
            if agenda.hold_until(c, now):
                return None
            if c.execute("SELECT 1 FROM broker_jobs WHERE kind='execute' AND status IN ('queued','running') "
                         "AND (not_before IS NULL OR not_before <= ?) LIMIT 1", (now,)).fetchone():
                return None
            agenda.refresh(c, now)
            op = agenda.open_item(c)
            if op is not None:
                if not self._preempt_due(c, op, now_dt):
                    return None
                status = agenda.set_aside(c, op["id"], reason="not answered; a more urgent item came up", now=now)
                self.log({"event": "agenda_preempt", "item": op["id"], "status": status})
            else:
                hold = store.iso(now_dt - timedelta(seconds=AGENDA_CARD_HOLD_S))
                if c.execute("SELECT 1 FROM proposals WHERE state='pending' AND tg_message_id IS NOT NULL "
                             "AND created_at > ? LIMIT 1", (hold,)).fetchone():
                    return None
                fu = store.iso(now_dt - timedelta(seconds=AGENDA_FOLLOW_UP_S))
                if c.execute("SELECT 1 FROM proposals WHERE kind='change' AND state='applied' AND "
                             "result_json LIKE '%waiting%' AND decided_at > ? LIMIT 1", (fu,)).fetchone():
                    return None
            return agenda.take_next(c, now)

    def _preempt_due(self, c, op, now_dt) -> bool:
        """A `now` item may take over an open `next` item that the owner left unanswered."""
        from lib.desk import agenda, store
        opened = store.parse_ts(op.get("opened_at"))
        if op["priority"] <= agenda.NOW or opened is None:
            return False
        if (now_dt - opened).total_seconds() < AGENDA_PREEMPT_S:
            return False
        if self.last_owner_wall is not None and self.last_owner_wall >= op["opened_at"]:
            return False
        return any(x["priority"] == agenda.NOW for x in agenda.due(c, store.iso(now_dt)))

    def agenda_recover(self):
        """At start: an open item the owner never saw goes back in line."""
        from lib.desk import agenda
        with self.led.connect() as c:
            back = agenda.recover(c)
        if back is not None:
            self.log({"event": "agenda_recovered", "item": back})
        return back

    def after_turn(self, owners, item, failed):
        """The agenda after a turn. The open item counts as seen. An open item with no
        pending card closes when the owner wrote after it came up: it needed no decision."""
        from lib.desk import agenda, store
        now = store.now_iso()
        with self.led.connect() as c:
            op = agenda.open_item(c)
            if op is not None:
                agenda.mark_presented(c, op["id"])
            if owners and not failed and op is not None and op.get("opened_at") and \
                    max(str(o["created_at"]) for o in owners) > op["opened_at"] and not agenda.pending_cards(c, op):
                agenda.close(c, op["id"], reason="the owner wrote after it came up; it needed no decision", now=now)
                self.log({"event": "agenda_closed", "items": [[op["id"], "answered"]]})

    # --- after the reply -------------------------------------------------------------
    def after_reply(self, send, failed) -> bool:
        """The cards and Python notes the desk's tools made go after its last bubble, so the
        card is the newest message. They go even after an error or a /stop: a
        proposed card the owner never sees could never be tapped."""
        from lib.desk import agenda, store
        t = self.turn
        item = t.token if t.proactive else None
        if self.dry:
            return False
        self.send_held()
        stopped = item is not None and t.stopped_by_owner
        if stopped:
            # /stop in an agenda turn: the item goes back in line, and the agenda holds.
            with self.led.connect() as c:
                agenda.defer(c, item["id"], hours=0, now=store.now_iso())
                agenda.hold(c, store.iso(store.utc_now() + timedelta(hours=STOP_HOLD_H)))
        elif item is not None and t.model_bubbles == 0:
            # The desk said nothing (an error, a timeout, an empty turn): send the item as written.
            self.send_item_plain(item)
        if not stopped:
            self.send_open_cards()
        owner_ids = [int(m) for m in t.msg_ids if m is not None]
        owners = self._owner_rows(owner_ids)
        self.after_turn(owners, item, failed)
        if not t.crashed:
            # A crashed turn leaves its owner rows undelivered.
            with self.led.connect() as c:
                ids = [o["id"] for o in owners] + list(self._update_ids)
                c.executemany("UPDATE chat_messages SET delivered_to_session=1 WHERE id=?", [(i,) for i in ids])
        self._update_ids = []
        self.log({"event": "turn", "owners": len(owners), "bubbles": t.model_bubbles, "failed": failed,
                  "crashed": t.crashed, "stopped": t.stopped_by_owner,
                  **({"item": item["id"]} if item is not None else {})})
        return False

    def _owner_rows(self, mids):
        if not mids:
            return []
        with self.led.connect() as c:
            q = ",".join("?" * len(mids))
            return [dict(r) for r in c.execute(
                f"SELECT * FROM chat_messages WHERE role='owner' AND chat_id=? AND tg_message_id IN ({q}) ORDER BY id",
                (str(self.chat_id), *mids)).fetchall()]

    def send_item_plain(self, item):
        """Send an agenda item as written (the analyst's report, the brief), in whole paragraphs."""
        from lib.desk import agenda, tools as dtools
        source = _ITEM_SOURCE.get(item.get("kind"), "system")
        for m in agenda.plain_messages(item, dtools.SAY_LIMIT):
            self.box.send(_to_telegram_html(m), source=source)
        self.log({"event": "agenda_plain", "item": item["id"]})

    def send_held(self):
        """Send what the desk's tools held for the end of the turn, in order: a Python note
        (``text``) or a card (once; a card already in the chat is skipped)."""
        held, self.ts.after = list(self.ts.after), []
        for kind, value, card in held:
            if kind == "text":
                self.box.send(value, source="system", delivered=1)
            else:
                self.send_card_once(value, card)

    def send_open_cards(self):
        """Send each pending card of the open item that is not in the chat yet."""
        from lib.desk import agenda
        with self.led.connect() as c:
            it = agenda.open_item(c)
            pids = agenda.unsent_cards(c, it)
        for pid in pids:
            self.send_card_once(pid, (it.get("cards") or {}).get(str(pid)))

    def send_card_once(self, pid, card=None):
        """Send a card that is not in the chat yet, once: a second caller at the same time,
        or a card already sent, sends nothing. Only ``outbox.send_card`` sends a card: it
        stores the ``tg_message_id`` that a tap must come from."""
        from lib.desk import outbox, proposals
        with self._lock:
            if pid in self.cards_sending:
                return None
            self.cards_sending.add(pid)
        try:
            with self.led.connect() as c:
                p = proposals.get_proposal(c, pid)
            if p is None or p.get("tg_message_id") is not None:
                return None
            return outbox.send_card(self.led, self.box, self.runtime.cfg, pid, card=card)
        finally:
            with self._lock:
                self.cards_sending.discard(pid)

    # --- between polls -------------------------------------------------------------------
    def on_poll(self):
        """After each poll: wake the broker for a held order whose time came, and the
        broker watch. Both send through the outbox; nothing returns to the library."""
        if self.dry:
            return []
        try:
            self.release_held()
        except Exception as e:  # noqa: BLE001 — the loop never stops
            errlog.report("chat", e)
            self.log({"event": "release_error", "error": f"{type(e).__name__}: {e}"})
        try:
            self.check_watches()
        except Exception as e:  # noqa: BLE001
            errlog.report("chat", e)
            self.log({"event": "watch_error", "error": f"{type(e).__name__}: {e}"})
        return []

    def start_ticker(self, stop, every_s=RELEASE_EVERY_S):
        """The loop makes no poll while a turn runs, so on_poll waits for the turn. This
        thread runs the same work every ``every_s``, also during a turn: a held order goes at
        its send time, and its card loses Cancel then."""
        def loop():
            while not stop.wait(every_s):
                self.on_poll()
        th = threading.Thread(target=loop, name="quiver-release", daemon=True)
        th.start()
        return th

    def release_held(self):
        """Wake the broker for each held execute job whose send time came.
        The card loses its Cancel button, and the broker watch starts. ``released`` keeps
        one wake per job; after a restart a due job gets one more wake, which is harmless."""
        from lib.desk import store
        now = store.now_iso()
        with self.led.connect() as c:
            rows = c.execute("SELECT j.id, j.proposal_id, p.tg_message_id FROM broker_jobs j "
                             "JOIN proposals p ON p.id = j.proposal_id WHERE j.kind='execute' AND "
                             "j.status='queued' AND j.not_before IS NOT NULL AND j.not_before <= ?",
                             (now,)).fetchall()
        with self._lock:                   # the ticker thread and on_poll: one wake per job
            due = [tuple(r) for r in rows if r[0] not in self.released]
            self.released.update(r[0] for r in due)
        if not due:
            return []
        store.touch_trigger(self.runtime.root, "broker")
        for job_id, pid, mid in due:
            self.log({"event": "release", "job": job_id, "proposal_id": pid})
            if mid:
                self.box.set_label(mid, "Approved")
            self.broker_watch(pid)
        return due

    def broker_watch(self, pid):
        """Check in ``BROKER_WATCH_S`` that the broker started the trade (on_poll runs it)."""
        with self._lock:
            self.watches.append((pid, self.wall() + BROKER_WATCH_S))

    def check_watches(self):
        """The broker watches that are due: a note when the job of the decision is still queued.
        A trade has an execute job, a cancel card a query job, and a change whose trade waits
        on a snapshot a snapshot job."""
        now = self.wall()
        with self._lock:
            due = [w for w in self.watches if w[1] <= now]
            self.watches = [w for w in self.watches if w[1] > now]
        out = []
        for pid, _ in due:
            with self.led.connect() as c:
                row = c.execute(
                    "SELECT 1 FROM broker_jobs WHERE status='queued' AND ("
                    "(kind='execute' AND recovery=0 AND proposal_id=?1) OR "
                    "(kind='query' AND json_extract(payload_json, '$.proposal_id')=?1) OR "
                    "(kind='snapshot' AND requested_by='follow_up' AND EXISTS (SELECT 1 FROM proposals "
                    "WHERE id=?1 AND result_json LIKE '%waiting%')))", (pid,)).fetchone()
            if row:
                self.send_text(f"The broker has not started #{pid} yet.", source="system")
                out.append(pid)
        return out

    # --- taps -------------------------------------------------------------------------------
    def on_tap(self, data, tap) -> bool:
        """A tap on a desk button. telegrammar checked the owner and the chat
        (``tap_authorised``); ``approvals.handle_tap`` checks them again, with the message,
        the nonce, the state and the expiry. ``tap.stale``: the chat was offline when the tap
        came, so nothing runs."""
        from lib.desk import approvals, store
        if data == "noop":
            # A label button ("Approved", "Approved, sends Thu 9:40 AM ET"): nothing to do.
            tap.answer()
            return True
        if tap.stale:
            tap.answer(OFFLINE, alert=True)
            self.log({"event": "tap_offline", "message_id": tap.message_id})
            return True
        self.last_owner_wall = store.now_iso()
        try:
            res = approvals.handle_tap(self.led, self.runtime.cfg, callback_data=data, from_id=tap.from_id,
                                       chat_id=tap.chat_id, message_id=tap.message_id, owner_ids=self.owner_ids)
            # A tap that leaves the card unchanged answers with a popup: a two-second toast
            # makes a refused tap look like a dead button.
            alert = bool(res.get("alert") or (not res.get("label") and not res.get("buttons")))
            tap.answer(str(res["answer"])[:200], alert=alert)
            self._after_decision(res, tap.message_id)
            self.log({"event": "tap", "result": {k: res.get(k) for k in ("answer", "label", "ok", "proposal_id")}})
        finally:
            self.last_tap_at = self.wall()
        return True

    def _after_decision(self, res, card_message_id, *, hold_messages=False):
        """What a decision (a tap or the owner's words) names: the card's new buttons or
        label, the triggers, the messages, the relabels and the follow-up cards. With
        ``hold_messages`` (a decision from the desk's tool) the notes wait for the end of the
        turn, after the desk's message."""
        from lib.desk import agenda, store
        if res.get("buttons") and card_message_id:
            self.box.set_buttons(card_message_id, res["buttons"])
        elif res.get("label") and card_message_id:
            self.box.set_label(card_message_id, res["label"])
        for t in res.get("touch", []):
            store.touch_trigger(self.runtime.root, t)
        for m in res.get("messages", []):
            if hold_messages:
                self.ts.after.append(("text", m, None))
            else:
                self.send_text(m, source="proposal")
        for old in res.get("superseded", []) or []:
            self._relabel(old)
        if res.get("cards") and res.get("proposal_id"):
            # The trade card after a Confirm joins the item of the change, so the item stays
            # open until the owner taps the trade too.
            with self.led.connect() as c:
                it = agenda.item_of_proposal(c, res["proposal_id"])
                for pid in res["cards"]:
                    if it is not None:
                        agenda.attach(c, it["id"], pid)
        for pid in res.get("cards", []):
            if hold_messages:
                self.ts.after.append(("card", pid, None))
            else:
                self.send_card_once(pid)
        with self.led.connect() as c:
            closed = agenda.refresh(c, store.now_iso())
        if closed:
            self.log({"event": "agenda_closed", "items": closed})
        if res.get("ok") and "broker" in res.get("touch", []) and res.get("proposal_id"):
            self.broker_watch(res["proposal_id"])

    def _relabel(self, pid):
        from lib.desk import proposals
        with self.led.connect() as c:
            p = proposals.get_proposal(c, pid)
        if p and p.get("tg_message_id"):
            label = f"Replaced by #{p['superseded_by']}" if p.get("superseded_by") else "Replaced"
            self.box.set_label(p["tg_message_id"], label)

    # --- decisions in words ---------------------------------------------------------
    def _read(self, text, cards) -> dict:
        """What the owner's message says about ``cards``: ``reading.read_reply``."""
        if self.read_reply is not None:
            return self.read_reply(text, cards)
        from lib.desk import reading
        return reading.read_reply(self.runtime, text, cards)

    def decide_words(self, msg) -> bool:
        """A typed "yes, approve" or "cancel" on a card (``approvals.handle_words``). A message
        that is only the decision ends here: a reaction and no desk turn. A message with more
        in it is decided here, then the desk answers the rest. Returns True when the desk has
        nothing left to answer. In a private chat the chat id is the owner's user id
        (telegrammar ``authorised``)."""
        from lib.desk import approvals, reading, store
        try:
            res = approvals.handle_words(self.led, self.runtime.cfg, chat_id=msg.chat_id,
                                         owner_message_id=int(msg.message_id), from_id=msg.chat_id,
                                         owner_ids=self.owner_ids, read=self._read, reply_to=msg.reply_to_id)
        except reading.Unread as e:
            # Nothing is decided. The desk turn runs, and its approve_card reads it again.
            self.log({"event": "words_unread", "error": str(e)[:500]})
            return False
        if res is None:
            return False
        self.last_owner_wall = store.now_iso()
        try:
            self._after_decision(res, res.get("card_message_id"))
        finally:
            self.last_tap_at = self.wall()
        pure = res.get("pure")
        self.log({"event": "words_decision", "pure": pure,
                  "result": {k: res.get(k) for k in ("answer", "ok", "proposal_id", "intent")}})
        if not pure:
            return False
        emoji = "\U0001f44d" if res.get("ok") else "\U0001f914"
        msg.react(emoji)
        with self.led.connect() as c:
            c.execute("UPDATE chat_messages SET delivered_to_session=1, reaction=?, reacted_at=? "
                      "WHERE chat_id=? AND tg_message_id=?",
                      (emoji, store.now_iso(), str(msg.chat_id), int(msg.message_id)))
        return True

    def approve_by_words(self, proposal_id, owner_message_id) -> dict:
        """The desk's ``approve_card`` tool, on the chat's tool thread. The desk names the card
        and the owner message. Python checks that the message is the owner's, in this turn, and
        the reader that it says yes (or no) to that card. Returns what the tool tells the desk."""
        from lib.desk import approvals, reading
        if int(owner_message_id) not in (self.ts.owner_message_ids or []):
            return {"ok": False, "error": f"message {owner_message_id} is not an owner message of this turn"}
        try:
            res = approvals.handle_words(self.led, self.runtime.cfg, chat_id=self.chat_id,
                                         owner_message_id=int(owner_message_id), from_id=self.chat_id,
                                         owner_ids=self.owner_ids, read=self._read,
                                         proposal_id=int(proposal_id), from_desk=True)
        except reading.Unread as e:
            self.log({"event": "words_unread", "via": "desk", "error": str(e)[:500]})
            return {"ok": False, "error": "the reply could not be read just now, so nothing is decided; "
                                          "ask the owner to tap the button on the card"}
        if res is None:
            return {"ok": False, "error": "the owner's message does not say yes or no to a card in plain words; "
                                          "ask them in one short line"}
        self._after_decision(res, res.get("card_message_id"), hold_messages=True)
        self.log({"event": "words_decision", "via": "desk",
                  "result": {k: res.get(k) for k in ("answer", "ok", "proposal_id", "intent")}})
        return {"ok": bool(res.get("ok")), "proposal_id": res.get("proposal_id"), "intent": res.get("intent"),
                "result": res.get("answer"),
                "note": "Python sends the owner the exact result after your message. Do not repeat it."}

    # --- the ledger mirror ----------------------------------------------------------------
    def on_sent(self, chat_id, text, kind, message_ids):
        """Each bubble the library sent goes into ledger ``chat_messages`` (the chat log)."""
        from lib.desk import store
        if self.dry or str(chat_id) != str(self.chat_id):
            return
        source = "chat" if kind in ("reply", "interim") else "system"
        with self.led.connect() as c:
            store.insert_desk_message(c, chat_id=chat_id, text=text, source=source, now=store.now_iso(),
                                      tg_message_id=(message_ids or [None])[-1], delivered=1)

    def on_reaction(self, chat_id, message_id, emoji):
        from lib.desk import store
        if self.dry:
            return
        with self.led.connect() as c:
            c.execute("UPDATE chat_messages SET reaction=?, reacted_at=? WHERE chat_id=? AND tg_message_id=?",
                      (emoji, store.now_iso(), str(chat_id), int(message_id)))

    # --- failures ---------------------------------------------------------------------
    def on_error(self, exc):
        """A failed turn: log it, page on a login failure, and give the owner's line. An
        agenda turn gets no line (the bridge sends the item as written). A stop gets the
        library's own line."""
        from lib import market
        text = str(exc)
        kind = classify_error(text)
        agent_kind = getattr(exc, "kind", "failed")
        self.log({"event": "turn_error", "kind": kind, "agent_kind": agent_kind, "error": text[:2000]})
        if kind == "auth":
            if self.page:
                self.page("auth_error", "desk", text[:300])
            else:
                import runner_common as rc
                rc._maybe_alert(self.led, kind="auth_error", stage="desk", day=market.trading_day_et(),
                                now_iso=datetime.now(timezone.utc).isoformat(), event_detail=text[:300],
                                secrets=self.secrets)
        if agent_kind == "stopped" or self.turn.proactive:
            return None
        if kind == "auth":
            return ROTATE
        if kind == "limit":
            return f"I hit a usage limit: {text.strip()[:300]}"
        if agent_kind == "timeout":
            return TOO_LONG
        first = (text.strip().splitlines() or ["unknown error"])[0][:300]
        return f"I hit an error: {first}"


# --- the builder (run and ask) -----------------------------------------------------------

def child_env(runtime) -> dict:
    """The env that each `claude` child gets on top of the scrubbed env."""
    from lib.desk import agent
    env = {"CLAUDE_CONFIG_DIR": agent.DESK_CONFIG_DIR, "DISABLE_AUTOUPDATER": "1", "ENABLE_TOOL_SEARCH": "false"}
    if runtime.config_dir and runtime.config_dir != agent.DESK_CONFIG_DIR and \
            not runtime.config_dir.endswith("claude-config"):
        env["CLAUDE_CONFIG_DIR"] = runtime.config_dir
    return env


class _Sink:
    """The bridge log as the telegrammar trace sink: every record is one JSON line."""

    def __init__(self, tools: DeskTools):
        self.tools = tools
        self.turns = []        # the chat.turn records, for the ask exit code

    def emit(self, kind, severity, fields):
        rec = dict(fields)
        if isinstance(rec.get("prompt"), str):
            rec["prompt"] = rec["prompt"][:4000]
        if rec.get("traceback"):          # the telegrammar library caught a defect
            errlog.report_stack("chat", f"{kind}: {rec.get('error', '')}", str(rec["traceback"]))
        self.tools.log({"event": kind, "severity": severity, **rec})

    @contextlib.contextmanager
    def span(self, kind, severity, new_trace, fields):
        rec = dict(fields)
        started = time.monotonic()
        try:
            yield rec
        except BaseException as exc:
            rec["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            rec["duration_ms"] = round((time.monotonic() - started) * 1000, 1)
            if kind == "chat.turn":
                self.turns.append(rec)
            self.emit(kind, "WARNING" if "error" in rec or "agent_error" in rec else severity, rec)


def build(runtime, secrets, *, telegram=True, led=None, transport=None, page=None, log_path=None,
          state_dir=None, api=None, claude_bin=None, wall=time.time, deny_tools=False, dry=False,
          agent_runtime=None, tap_stale_s=OFFLINE_TAP_S, peek_every_s=2.0, react_model=None, read_reply=None):
    """The one builder of ``run`` and ``ask``: the same Config, DeskTools and ClaudeCLI.
    ``telegram=None`` makes a terminal chat (``ask``). Returns the Chat; ``chat.tools`` is
    the DeskTools and ``chat.sink`` the trace sink."""
    from lib.desk import agent, store
    from lib.ledger import Ledger
    from lib.prompts import load_prompt
    led = led or Ledger(runtime.ledger_db)
    lines = Lines(not_authorized=NOT_AUTHORIZED, stop_done=STOP_OWNER, stop_idle=STOP_IDLE)
    tools = DeskTools(runtime=runtime, secrets=secrets, led=led, transport=transport, page=page,
                      log_path=log_path, lines=lines, deny_tools=deny_tools, dry=dry, read_reply=read_reply)

    def offset_load():
        v = tools.state("tg_offset")
        return int(v) if v not in (None, "") else None

    def poll_time_load():
        dt = store.parse_ts(tools.state("last_poll_at"))
        return dt.timestamp() if dt else None

    def poll_time_save(t):
        tools.set_state("last_poll_at", store.iso(datetime.fromtimestamp(float(t), tz=timezone.utc)))

    kw = {"api": api} if api else {}
    cfg = Config(name="quiver", token=secrets.telegram_bot_token or "unset", owner_chats=tuple(secrets.owner_ids),
                 state_dir=state_dir or Path(runtime.ledger_db).parent / "chat",
                 persona=load_prompt("desk"), about="Quiver, an investing desk, to its owner",
                 model=runtime.desk_model, claude_bin=claude_bin or runtime.claude_bin or "claude",
                 timeout_s=TURN_TIMEOUT_S, react_model=react_model or runtime.classifier_model, stale_s=STALE_S,
                 backlog_s=BACKLOG_S, intake="at_least_once",
                 offset_load=offset_load, offset_save=lambda n: tools.set_state("tg_offset", int(n)),
                 poll_time_load=poll_time_load, poll_time_save=poll_time_save, poll_s=LONG_POLL_SEC,
                 server_name="desk", max_turns=agent.DESK_MAX_TURNS, child_env=child_env(runtime),
                 builtin_tools=("WebSearch",), taps_during_turn=True, messages_during_turn=True,
                 show_message_ids=True, tap_stale_s=tap_stale_s, peek_every_s=peek_every_s, lines=lines,
                 sources={"system": " (Python note)", "proposal": " (card)", "analyst": " (analyst)",
                          "monitor": " (monitor)", "brief": " (brief)", "execution": " (broker)"}, **kw)
    sink = _Sink(tools)
    trace.set_sink(sink.emit, span=sink.span)
    chat = Chat(cfg, tools, runtime=agent_runtime, telegram=telegram, wall=wall,
                log=lambda text: print(text, flush=True))
    chat.sink = sink
    return chat


def seed_history(chat) -> int:
    """At first start, when chat.db has no rows: copy the last day of ledger ``chat_messages``
    into chat.db, so the first turn has history. An owner row also gets an intake row with
    its Telegram id, so a re-delivered update is dropped: ``answered`` when it was already
    delivered, ``queued`` (it runs once) when not. telegrammar has no public call for it."""
    from lib.desk import store
    tools = chat.tools
    mem = chat.memory
    db = mem._db()
    if db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] or mem.kv_get("quiver_seeded"):
        return 0
    since = store.iso(store.utc_now() - timedelta(days=1))
    with tools.led.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM chat_messages WHERE chat_id=? AND created_at >= ? ORDER BY id",
            (str(tools.chat_id), since)).fetchall()]
    n = 0
    for r in rows:
        dt = store.parse_ts(r["created_at"])
        ms = int(dt.timestamp() * 1000) if dt else int(time.time() * 1000)
        owner = r["role"] == "owner"
        db.execute("INSERT INTO messages(time_ms, who, source, status, text, chat_id, tg_id, done_ms) "
                   "VALUES(?, ?, ?, 'sent', ?, ?, ?, ?)",
                   (ms, "owner" if owner else mem.bot_name, "chat" if owner else (r["source"] or "chat"),
                    r["text"], r["chat_id"], r["tg_message_id"], ms))
        if owner and r["tg_message_id"] is not None:
            db.execute("INSERT OR IGNORE INTO intake(time_ms, chat_id, tg_id, text, reply_to_id, reply_text, "
                       "date_s, status) VALUES(?, ?, ?, ?, NULL, NULL, ?, ?)",
                       (ms, r["chat_id"], int(r["tg_message_id"]), r["text"], ms / 1000,
                        "answered" if r["delivered_to_session"] else "queued"))
        n += 1
    mem.kv_set("quiver_seeded", int(time.time()))
    tools.log({"event": "seeded", "rows": n})
    return n


def ask(text, *, runtime=None, secrets=None, deny_tools=False, claude_bin=None) -> int:
    """One desk turn in the terminal: the same builder as ``run``, no Telegram, no
    agenda, no ledger marks. Exits non-zero when the turn failed."""
    from lib.desk import agent
    runtime = runtime or agent.Runtime.from_env()
    secrets = secrets or agent.Secrets.from_env()
    agent.scrub_process_env()
    import shutil
    import tempfile
    # A chat.db of its own: ``ask`` never opens the chat.db of the running service.
    state = tempfile.mkdtemp(prefix="quiver-ask-")
    chat = build(runtime, secrets, telegram=None, dry=True, deny_tools=deny_tools, claude_bin=claude_bin,
                 state_dir=Path(state))
    try:
        printed = chat.ask(text)
    finally:
        chat.close()
        shutil.rmtree(state, ignore_errors=True)
    rec = chat.sink.turns[-1] if chat.sink.turns else {}
    bad = rec.get("agent_error") or rec.get("error")
    print(json.dumps({"event": "ask", "bubbles": printed, "agent_error": bad}, default=str), flush=True)
    return 1 if bad or not printed else 0


def main(argv) -> int:
    from lib.desk import agent
    if argv[:1] == ["ask"]:
        rest = argv[1:]
        deny = rest[:1] == ["--deny-tools"]
        if deny:
            rest = rest[1:]
        if not " ".join(rest).strip():
            print("usage: chat_bridge.py ask [--deny-tools] TEXT", file=sys.stderr)
            return 2
        return ask(" ".join(rest), deny_tools=deny)
    runtime = agent.Runtime.from_env()
    secrets = agent.Secrets.from_env()
    agent.scrub_process_env()
    if not secrets.telegram_bot_token or not secrets.owner_ids:
        print(json.dumps({"event": "idle", "note": "TELEGRAM_BOT_TOKEN or TELEGRAM_ALLOWED_CHAT_IDS unset"}))
        return 0
    # The reaction model runs `claude` too, with no env of its own: it reads the config dir here.
    os.environ.update(child_env(runtime))
    chat = build(runtime, secrets)
    chat.tools.log({"event": "start", "desk_model": runtime.desk_model})
    seed_history(chat)
    chat.tools.agenda_recover()
    chat.tools.start_ticker(chat.stop)
    chat.serve()
    return 0


if __name__ == "__main__":
    errlog.install("chat")
    raise SystemExit(main(sys.argv[1:]))
