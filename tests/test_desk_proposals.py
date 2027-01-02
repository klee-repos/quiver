"""Trade proposals.

Test values: the TEST_BOOK book (ANET 25 band 5, CEG 15 band 5, SGOV 60 cash band 10), buffer
$5, ``min_trade_notional`` $5, and the snapshot ANET 2 sh at $150.00, CEG 1 at $300.00, SGOV 11
at $100.00, buying power $300.00 (deployable $2,000).

The ledger state comes only from the real producers. The seed sees ``sub_anet`` with its newest
entries dropped, so the real EDGAR sweep then finds them as new events. One seeded and swept
ledger is made once; each case starts from a copy of it in its own ``temp_root()``.
"""

from __future__ import annotations

import atexit
import contextlib
import copy
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import tempfile
import traceback
import urllib.parse
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from desk_fakes import (TEST_BOOK, FakeClock, FakeConn, FakePrices, FakeResolver, Results,
                        SecFixtures, fx, fx_bytes, rh_snap_file, seams, seed_desk, snapshot, temp_root)

from lib import market, notify, sizing
from lib.ledger import Ledger
from lib.desk import (agent, approvals, brief, documents, edgar, events, execution, findings, levels, news,
                      outbox, proposals, quotes, store, tools, learning, transcripts, valuation)
from lib.desk import settings as desk_settings
from lib.desk.proposals import ProposalError
from lib.dataflows.yfinance_news import fetch_news_items

r = Results("desk-proposals")

T0 = "2026-08-05T14:00:00Z"          # 10:00 ET, a Wednesday session
OWNER = 424242
CHAT = "424242"
ACC_10Q = "0001596532-26-000175"
ACC_8K = "0001596532-26-000174"
ACC_RECORD = "0001596532-26-000118"
HTML_CT = {"Content-Type": "text/html; charset=utf-8"}


def PX():
    return FakePrices({"ANET": 150.0, "CEG": 300.0, "SGOV": 100.0, "TSM": 100.0, "SPCX": 50.0})


def _dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --- the template ledger (built once) -----------------------------------------------

_TEMPLATE = {}


def _drop_new_filings(data):
    """Drop the 57 newest entries (and the 8-K 5.07 at index 96) of ``sub_anet``."""
    rec = data["filings"]["recent"]
    for k in rec:
        rec[k] = rec[k][57:96] + rec[k][97:]
    return data


def template_db() -> Path:
    if "db" in _TEMPLATE:
        return _TEMPLATE["db"]
    tmp = tempfile.mkdtemp(prefix="t2_props_tpl_")
    atexit.register(shutil.rmtree, tmp, True)
    out = Path(tmp) / "ledger.db"
    with temp_root() as root:
        clk = FakeClock(T0).pin_market()
        try:
            seed_desk(root, opener=SecFixtures(drop={"sub_anet": _drop_new_filings}))
            led, cfg = root.led(), root.cfg()
            with led.connect() as c:
                sett = desk_settings.effective(c, cfg)
            sw = events.sweep(led, settings=sett, seams=seams(), statuses=("holding",))
            assert len(sw["events"]) == 2, sw
            for t in ("TSM", "SPCX"):
                events.load_company(led, t, settings=sett, seams=seams(), status="candidate")
            src, dst = sqlite3.connect(str(root.db)), sqlite3.connect(str(out))
            src.backup(dst)
            src.close()
            dst.close()
        finally:
            clk.unpin()
    _TEMPLATE["db"] = out
    return out


class Ctx:
    def __init__(self, root, clk):
        self.root = root
        self.clk = clk
        self.led = root.led()
        self.cfg = root.cfg()
        self._mid = 900
        self.tg = FakeTG()
        self.box = outbox.Outbox(self.led, transport=self.tg, chat_id=CHAT, sleep=lambda s: None)

    def now(self) -> str:
        return store.iso(self.clk.now)

    def now_dt(self):
        return self.clk.now

    def at(self, when: str) -> None:
        self.clk.set(when)

    def gid(self) -> int:
        with self.led.connect() as c:
            return c.execute("SELECT id FROM strategy_goal WHERE status='active'").fetchone()[0]

    def q(self, sql, args=()):
        with self.led.connect() as c:
            return [dict(x) for x in c.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def owner_msg(self, text="please rebalance this", at=None) -> int:
        self._mid += 1
        with self.led.connect() as c:
            store.insert_owner_message(c, chat_id=CHAT, tg_message_id=self._mid, text=text,
                                       created_at=at or self.now())
        return self._mid

    def doc_id(self, accession, key) -> int:
        return self.one("SELECT id FROM documents WHERE accession=? AND section_key=?", (accession, key))["id"]

    def finding(self, doc_id: int, at: str, ticker="ANET") -> int:
        with self.led.connect() as c:
            d = store.get_document(c, doc_id)
            quote = findings.normalize(d["text"]).strip()[:150]
            return findings.record_finding(c, ticker=ticker, kind="other", claim="the analyst read this",
                                           quote=quote, document_id=doc_id, created_by="analyst", now=at)

    def snap(self, at=None, **kw):
        return snapshot(self.root, at=at or store.iso(self.clk.now - timedelta(minutes=5)), **kw)

    def prop(self, pid):
        with self.led.connect() as c:
            return proposals.get_proposal(c, pid)

    def legs(self, pid):
        return self.led.legs(pid)


class FakeTG:
    """The Bot API transport seam of ``outbox.Outbox``: records each call."""

    def __init__(self):
        self.calls = []
        self.mid = 5000

    def __call__(self, method, params):
        self.calls.append((method, json.loads(json.dumps(params))))
        if method == "sendMessage":
            self.mid += 1
            return {"ok": True, "result": {"message_id": self.mid}}
        return {"ok": True, "result": True}


@contextlib.contextmanager
def case(at=T0):
    tpl = template_db()
    with temp_root() as root:
        (root.path / "strategy.yaml").write_text(TEST_BOOK, encoding="utf-8")
        src, dst = sqlite3.connect(str(tpl)), sqlite3.connect(str(root.db))
        src.backup(dst)
        src.close()
        dst.close()
        clk = FakeClock(at).pin_market()
        try:
            yield Ctx(root, clk)
        finally:
            clk.unpin()


def build(c: Ctx, tickers, **kw):
    kw.setdefault("yf_price_fn", PX())
    with c.led.transaction() as conn:
        return proposals.build_trade(c.led, conn, cfg=c.cfg, tickers=list(tickers), **kw)


def owner_trade(c: Ctx, tickers, fraction=1.0, *, text="please rebalance this", evidence=(), mid=None, **kw):
    if mid is None:
        mid = c.owner_msg(text)
    return build(c, tickers, origin={"owner_message_id": mid}, fraction=fraction, rationale="You asked for it.",
                 evidence=list(evidence), created_by="desk", role="desk", turn_owner_ids=[mid], **kw)


def drift_trade(c: Ctx, tickers, **kw):
    return build(c, tickers, origin={}, python_origin="drift", rationale="The book drifted outside the agreed bands.",
                 evidence=[], created_by="monitor", **kw)


def event_trade(c: Ctx, eid, tickers=("ANET",), evidence=(), fraction=None, **kw):
    return build(c, tickers, origin={"event_id": eid}, fraction=fraction, rationale="The analyst read the new facts.",
                 evidence=list(evidence), created_by="analyst", role="analyst", **kw)


def refusal(fn):
    """The ProposalError text, or None when ``fn`` did not refuse."""
    try:
        fn()
    except ProposalError as e:
        return str(e)
    return None


class _VerdictCtx:
    """The members ``tools.t_record_verdict`` reads: ``conn()``, ``job``, ``role`` and ``now()``
    (for the forecast it writes).
    """

    def __init__(self, led):
        self.led = led
        self.job = None
        self.role = "analyst"

    def conn(self):
        return self.led.connect()

    def now(self):
        return store.utc_now()


# The stated chance that goes with each verdict in these cases.
P_OF = {"strengthened": 0.62, "intact": 0.52, "weakened": 0.4, "broken": 0.3}


def verdict(c: Ctx, eid: int, v: str):
    return tools.t_record_verdict(_VerdictCtx(c.led), {"event_id": eid, "verdict": v, "p_beat_benchmark": P_OF[v],
                                                        "summary": f"the analyst finds the thesis {v}"})


def queue(c: Ctx):
    return events.queue_analysis(c.led, now=c.now())


def tap(c: Ctx, pid: int, action="a", at=None):
    p = c.prop(pid)
    if p["tg_message_id"] is None:
        with c.led.connect() as conn:   # what outbox.send_card writes
            conn.execute("UPDATE proposals SET tg_chat_id=?, tg_message_id=? WHERE id=?", (CHAT, 70000 + pid, pid))
        p = c.prop(pid)
    return approvals.handle_tap(c.led, c.cfg, callback_data=f"p:{pid}:{p['nonce']}:{action}", from_id=OWNER,
                                chat_id=CHAT, message_id=p["tg_message_id"], owner_ids=[OWNER],
                                now_dt=at or c.now_dt(), yf_price_fn=PX())


def card_text(c: Ctx, built) -> str:
    with c.led.connect() as conn:
        return " ".join(notify.render_trade_card(proposals.trade_card_model(conn, built)))


def leg(built, ticker):
    return next((l for l in built["legs"] if l["ticker"] == ticker), None)


def near(a, b, tol=1e-6):
    return a is not None and b is not None and abs(float(a) - float(b)) <= tol


# --- refuse ---------------------------------------------------------------------------

def case_refuse():
    with case() as c:
        c.snap(at="2026-08-05T13:35:00Z")
        r.ok("refuse: control drift proposal builds", drift_trade(c, ["ANET"])["legs"])
        c.root.kill.write_text("stop")
        for name, fn in (("drift", lambda: drift_trade(c, ["ANET"])), ("owner", lambda: owner_trade(c, ["ANET"]))):
            e = refusal(fn)
            r.ok(f"refuse: KILL refuses a {name} trade", e is not None and "KILL" in e, e)
        c.root.kill.unlink()
        c.led.mark_halted(market.trading_day_et(), "daily loss 21% (test)")
        for name, fn in (("drift", lambda: drift_trade(c, ["ANET"])), ("owner", lambda: owner_trade(c, ["ANET"]))):
            e = refusal(fn)
            r.ok(f"refuse: halted=1 refuses a {name} trade", e is not None and "halted" in e, e)
    with case() as c:
        c.snap(at="2026-08-05T13:35:00Z")
        c.at("2026-08-06T15:35:01Z")          # 26 h + 1 s
        e = refusal(lambda: drift_trade(c, ["ANET"]))
        r.eq("refuse: a snapshot 26 h + 1 s old", e, "portfolio snapshot is stale; refresh it first")
        e = refusal(lambda: owner_trade(c, ["ANET"]))
        r.eq("refuse: a snapshot 26 h + 1 s old (owner)", e, "portfolio snapshot is stale; refresh it first")
        c.at("2026-08-06T15:34:00Z")          # 25 h 59 min
        r.ok("refuse: a 25 h 59 min snapshot passes", refusal(lambda: drift_trade(c, ["ANET"])) is None)
    with case() as c:
        c.snap()
        e = refusal(lambda: owner_trade(c, ["TSM"]))
        r.ok("refuse: a name not in the book", e is not None and "not in the book; propose add_company" in e, e)
        c.led.set_holding_status(c.gid(), "CEG", "removed", c.now())
        e = refusal(lambda: owner_trade(c, ["CEG"]))
        r.ok("refuse: a removed name", e is not None and "not in the book; propose add_company" in e, e)


# --- buy ------------------------------------------------------------------------------

def case_buy():
    with case() as c:
        c.snap()
        got = {}
        for f in (0.25, 0.5, 1.0):
            b = owner_trade(c, ["ANET"], f)
            got[f] = leg(b, "ANET")
            r.eq(f"buy: deployable is $2,000 (fraction {f})", round(b["deployable"], 2), 2000.0)
        r.eq("buy: T - v = $200 x 0.25 -> $50.00", (got[0.25]["side"], got[0.25]["dollars"]), ("buy", 50.0))
        r.eq("buy: x 0.5 -> $100.00", got[0.5]["dollars"], 100.0)
        r.eq("buy: x 1.0 -> $200.00", got[1.0]["dollars"], 200.0)
        e = refusal(lambda: owner_trade(c, ["ANET"], 0.3))
        r.ok("buy: fraction 0.3 refused", e is not None and "0.25, 0.5 or 1.0" in e, e)
    with case() as c:
        c.snap(buying_power=100.0)
        b = owner_trade(c, ["ANET"], 1.0)
        # money = min(bp - buffer, bp + SGOV value - floor) = min(95, 100 + 1100 - 60% x 1800)
        r.eq("buy: buying power $100 -> $95.00", leg(b, "ANET")["dollars"], 95.0)
    with case() as c:
        # ANET 2 at $150, CEG 1 at $300, SGOV 6 at $100, buying power $19.96: deployable
        # $1,219.96, T = $304.99, so T - v = $4.99.
        c.snap(positions={"ANET": 2, "CEG": 1, "SGOV": 6}, buying_power=19.96, equity=1219.96)
        with c.led.connect() as conn:
            base = proposals.valuation_base(conn, proposals.latest_snapshot(conn), c.now_dt(), PX())
        gap = 0.25 * base["deployable"] - base["values"]["ANET"]
        r.ok("buy: the producer gives T - v = $4.99", near(gap, 4.99, 1e-6), gap)
        e = refusal(lambda: owner_trade(c, ["ANET"], 1.0))
        r.ok("buy: T - v $4.99 -> no leg", e is not None and "ANET" in e and "within $5.00" in e, e)


# --- sell -----------------------------------------------------------------------------

def case_sell():
    with case() as c:
        c.snap(positions={"ANET": 5, "CEG": 1, "SGOV": 11}, equity=2450.0)
        want_full = sizing.resolve_target_sell_quantity(5.0, 150.0, 750.0, 612.5)
        r.eq("sell: the producer gives 0.916667 sh to the exact target", want_full, 0.916667)
        for f in (0.25, 0.5, 1.0):
            b = owner_trade(c, ["ANET"], f)
            lg = leg(b, "ANET")
            r.eq(f"sell: deployable $2,450 (fraction {f})", round(b["deployable"], 2), 2450.0)
            r.ok(f"sell: 0.916667 x {f}", lg and lg["side"] == "sell" and near(lg["quantity"], 0.916667 * f, 1.01e-6),
                 lg)
            r.ok(f"sell: never above held (fraction {f})", lg and lg["quantity"] <= 5.0, lg)
            if f == 1.0:
                # The exact target (25%), not the band edge (30%: 0.1 sh).
                r.ok("sell: to the exact target, not the band edge (G10)",
                     near(lg["weight_after"], 25.0, 1e-3) and not near(lg["quantity"], 0.1, 1e-3), lg)
    with case() as c:
        c.snap(positions={"ANET": 1.28534, "CEG": 1, "SGOV": 11})
        c.led.set_holding_status(c.gid(), "ANET", "exiting", c.now())
        b = owner_trade(c, ["ANET"], 0.5)
        r.eq("sell: exiting 1.285340 x 0.5 -> 0.642670", leg(b, "ANET")["quantity"], 0.64267)
        b = owner_trade(c, ["ANET"], 1.0)
        r.eq("sell: exiting x 1.0 -> 1.285340 exactly", leg(b, "ANET")["quantity"], 1.28534)
        r.eq("sell: the reserved row holds the exact quantity",
             c.one("SELECT quantity FROM orders WHERE proposal_id=?", (b["proposal_id"],))["quantity"], 1.28534)
    with case() as c:
        # A full exit is exempt from min_trade_notional: ANET 0.02 sh at $150 is $3.00.
        c.snap(positions={"ANET": 0.02, "CEG": 1, "SGOV": 11})
        c.led.set_holding_status(c.gid(), "ANET", "exiting", c.now())
        b = owner_trade(c, ["ANET"], 1.0)
        r.eq("sell: a $3.00 full exit is exempt from the $5 minimum", (leg(b, "ANET")["side"], leg(b, "ANET")["quantity"]),
             ("sell", 0.02))


# --- entry_max --------------------------------------------------------------------------

def case_entry_max():
    with case() as c:
        c.led.upsert_target_holding(goal_id=c.gid(), sleeve="AI Networking", ticker="ANET", target_weight=25.0,
                                    band=5.0, status="active", book="core_test", quotable=True, proxy_ticker=None,
                                    updated_at=c.now(), entry_price_max=150.0)
        c.snap(at="2026-08-05T13:50:00Z", positions={"ANET": 2, "SGOV": 11},
               quotes={"ANET": 150.01, "CEG": 300.0, "SGOV": 100.0})
        b = owner_trade(c, ["ANET", "CEG"], 1.0)
        r.ok("entry_max: quote 150.01 skips the ANET leg", leg(b, "ANET") is None and leg(b, "CEG") is not None, b["legs"])
        sk = [s for s in b["skipped"] if s["ticker"] == "ANET"]
        r.ok("entry_max: the skip names the price and the limit", sk and "150.01" in sk[0]["reason"]
             and "150.00" in sk[0]["reason"], b["skipped"])
        txt = card_text(c, b)
        r.ok("entry_max: the card names the skipped leg", "Left out ANET" in txt and "$150.01" in txt, txt)
        r.eq("entry_max: no ANET order row", c.one("SELECT COUNT(*) n FROM orders WHERE proposal_id=? AND ticker='ANET'",
                                                  (b["proposal_id"],))["n"], 0)
        c.at("2026-08-05T14:10:00Z")
        c.snap(at="2026-08-05T14:05:00Z", positions={"ANET": 2, "SGOV": 11},
               quotes={"ANET": 150.0, "CEG": 300.0, "SGOV": 100.0})
        b = owner_trade(c, ["ANET", "CEG"], 1.0)
        r.ok("entry_max: quote 150.00 keeps the ANET leg", leg(b, "ANET") is not None
             and leg(b, "ANET")["quote"] == 150.0, b["legs"])


# --- order_scale ----------------------------------------------------------------------

def case_order_scale():
    with case() as c:
        # Deployable $2,000: ANET 2.8 sh at $150 (T - v = $80), CEG 1 at $260 (T - v = $40),
        # SGOV 12.2 at $100, buying power $100: money = min(95, 100 + 1220 - 1200) = $95.
        c.snap(positions={"ANET": 2.8, "CEG": 1, "SGOV": 12.2}, quotes={"ANET": 150.0, "CEG": 260.0, "SGOV": 100.0},
               buying_power=100.0)
        b = owner_trade(c, ["ANET", "CEG"], 1.0)
        r.eq("order_scale: $80 + $40 with $95 free -> $63.33 + $31.67",
             (leg(b, "ANET")["dollars"], leg(b, "CEG")["dollars"]),
             (round(80 * 95 / 120, 2), round(40 * 95 / 120, 2)))
        r.eq("order_scale: the plan numbers", (leg(b, "ANET")["dollars"], leg(b, "CEG")["dollars"]), (63.33, 31.67))
        r.ok("order_scale: scaled is true", b["scaled"] is True, b)
        txt = card_text(c, b)
        r.ok("order_scale: the card says the buys were scaled", "scaled" in txt.lower(), txt)
    with case() as c:
        # cash_floor_pct 50: the cash measure leaves room, so bp - buffer ($95) binds.
        with c.led.connect() as conn:
            desk_settings.write(conn, "cash_floor_pct", 50.0, c.now(), None)
        c.snap(positions={"ANET": 2, "CEG": 1, "SGOV": 11.7}, quotes={"ANET": 190.0, "CEG": 350.0, "SGOV": 100.0},
               buying_power=100.0)
        b = owner_trade(c, ["ANET", "CEG"], 1.0)
        seqs = [(l["seq"], l["ticker"], l["side"]) for l in b["legs"]]
        r.eq("order_scale: sells first by leg_seq", seqs, [(1, "CEG", "sell"), (2, "ANET", "buy")])
        rows = c.q("SELECT leg_seq, ticker, side FROM orders WHERE proposal_id=? ORDER BY leg_seq", (b["proposal_id"],))
        r.eq("order_scale: the reserved rows keep the order", [(x["leg_seq"], x["ticker"], x["side"]) for x in rows],
             [(1, "CEG", "sell"), (2, "ANET", "buy")])
        proceeds = leg(b, "CEG")["quantity"] * leg(b, "CEG")["quote"]
        r.ok("order_scale: about $50 of sell proceeds", near(proceeds, 50.0, 0.01), proceeds)
        r.ok("order_scale: $50 of sell proceeds -> no scaling", b["scaled"] is False and leg(b, "ANET")["dollars"] == 120.0,
             b["legs"])
        b2 = owner_trade(c, ["ANET"], 1.0)
        r.ok("order_scale: without the sell the same buy is scaled to $95", b2["scaled"] is True
             and leg(b2, "ANET")["dollars"] == 95.0, b2["legs"])
    with case() as c:
        # cash_floor_pct 10 (floor $200 at deployable $2,000). Buying power $100, SGOV $1,300.
        with c.led.connect() as conn:
            desk_settings.write(conn, "cash_floor_pct", 10.0, c.now(), None)
        c.snap(positions={"ANET": 2, "CEG": 1, "SGOV": 13}, buying_power=100.0)
        b = owner_trade(c, ["ANET"], 1.0)
        dollars = leg(b, "ANET")["dollars"]
        r.eq("order_scale: G9 the cash measure is buying power + SGOV value (buy $95)", dollars, 95.0)
        r.ok("order_scale: G9 the cash measure stays >= $200", 100.0 + 1300.0 - dollars >= 200.0, dollars)
    with case() as c:
        with c.led.connect() as conn:
            desk_settings.write(conn, "cash_floor_pct", 70.0, c.now(), None)
        c.snap()                    # cash measure $300 + $1,100 = $1,400 = 70% of $2,000
        e = refusal(lambda: owner_trade(c, ["ANET"], 1.0))
        r.ok("order_scale: a floor at the cash measure allows no buy", e is not None and "no order" in e, e)


# --- reserve ----------------------------------------------------------------------------

def case_reserve():
    with case() as c:
        c.snap(positions={"ANET": 2, "CEG": 2, "SGOV": 8})
        b = owner_trade(c, ["ANET", "CEG"], 1.0)
        rows = c.q("SELECT * FROM orders WHERE proposal_id=? ORDER BY leg_seq", (b["proposal_id"],))
        r.eq("reserve: one row per leg", len(rows), len(b["legs"]))
        r.eq("reserve: two legs (a CEG sell, an ANET buy)", [(x["ticker"], x["side"]) for x in rows],
             [("CEG", "sell"), ("ANET", "buy")])
        for x, lg in zip(rows, b["legs"]):
            t = x["ticker"]
            try:
                ok_uuid = uuid.UUID(x["ref_id"]).version == 4
            except ValueError:
                ok_uuid = False
            r.ok(f"reserve: {t} ref_id is a UUID", ok_uuid, x["ref_id"])
            r.eq(f"reserve: {t} state, type, proposal_id, leg_seq",
                 (x["state"], x["type"], x["proposal_id"], x["leg_seq"]), ("proposed", "market", b["proposal_id"], lg["seq"]))
            r.eq(f"reserve: {t} quote_at_proposal", x["quote_at_proposal"], {"ANET": 150.0, "CEG": 300.0}[t])
            r.eq(f"reserve: {t} trade_date = the session date of expires_at (G7)", x["trade_date"], "2026-08-05")
            r.eq(f"reserve: {t} not finalized, not submitted", (x["finalized"], x["submitted_at"]), (0, None))
        sell, buy = rows
        r.ok("reserve: the sell has a quantity and no dollar_amount", sell["quantity"] == 1.0 and sell["dollar_amount"] is None,
             sell)
        r.ok("reserve: the buy has a dollar_amount and no quantity", buy["dollar_amount"] == leg(b, "ANET")["dollars"]
             and buy["dollar_amount"] > 0 and buy["quantity"] is None, buy)
        r.eq("reserve: the ref_ids are distinct", len({x["ref_id"] for x in rows}), 2)
    with case(at="2026-08-05T20:40:00Z") as c:   # 16:40 ET, after the close
        c.snap()
        b = drift_trade(c, ["ANET"])
        p = c.prop(b["proposal_id"])
        r.eq("reserve: a 16:40 proposal expires at the next close", p["expires_at"], "2026-08-06T20:00:00Z")
        r.eq("reserve: its legs carry the session date of expires_at (G7)",
             c.one("SELECT trade_date FROM orders WHERE proposal_id=?", (b["proposal_id"],))["trade_date"], "2026-08-06")


# --- origin_event -----------------------------------------------------------------------

def _event_ids(c):
    rows = {x["dedup_key"]: x["id"] for x in c.q("SELECT id, dedup_key FROM events")}
    return rows[f"filing:{ACC_10Q}"], rows[f"filing:{ACC_8K}"]


def _price_event(conn, c, status):
    """A price_level event row as ``levels.check_levels`` writes it, in a given status."""
    return store.create_event(conn, dedup_key=f"level:ANET:buy_below:{status}", ticker="ANET", type="price_level",
                              now=c.now(), status=status,
                              detail={"level": "buy_below", "price": 155.0, "quote": 150.0, "source": "snapshot:1"})


def case_origin_event():
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        e10q, e8k = _event_ids(c)
        fresh = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T14:20:00Z")
        old = c.finding(c.doc_id("0001596532-26-000013", "10-K:7"), "2026-08-05T13:50:00Z")
        with c.led.connect() as conn:
            drift_eid = store.create_event(conn, dedup_key="drift:2026-08-05", ticker="ANET", type="drift",
                                           detail={"tickers": ["ANET"]}, now=c.now(), status="noted")
            rec_eid = store.create_event(conn, dedup_key=f"filing:{ACC_RECORD}", ticker="ANET", type="filing",
                                         detail={"accession": ACC_RECORD, "form": "8-K", "items": "5.07"},
                                         now=c.now(), status="new")
            st_ids = {}
            for st in ("queued", "noted", "failed"):
                st_ids[st] = _price_event(conn, c, st)
        r.eq("origin_event: the sweep made a filing and an earnings event",
             [c.one("SELECT type FROM events WHERE id=?", (i,))["type"] for i in (e10q, e8k)], ["filing", "earnings"])
        r.eq("origin_event: the record filing is tier record",
             c.one("SELECT tier FROM filings WHERE accession=?", (ACC_RECORD,))["tier"], "record")
        queue(c)        # new -> queued: the two sweep events and the record one
        for eid in (e10q, e8k, rec_eid):
            verdict(c, eid, "strengthened")
        with c.led.connect() as conn:
            st_ids["new"] = _price_event(conn, c, "new")
        ev = ["finding:%d" % fresh]
        cases = [
            ("a missing event", lambda: event_trade(c, 999999, evidence=ev), "does not exist"),
            ("type drift", lambda: event_trade(c, drift_eid, evidence=ev), "cannot back a trade"),
            ("a record filing", lambda: event_trade(c, rec_eid, evidence=ev), "not a redecide filing"),
            ("status new", lambda: event_trade(c, st_ids["new"], evidence=ev), "is new"),
            ("status queued", lambda: event_trade(c, st_ids["queued"], evidence=ev), "is queued"),
            ("status noted", lambda: event_trade(c, st_ids["noted"], evidence=ev), "is noted"),
            ("status failed", lambda: event_trade(c, st_ids["failed"], evidence=ev), "is failed"),
            ("a foreign ticker", lambda: event_trade(c, e10q, tickers=("CEG",), evidence=ev), "not CEG"),
            ("evidence older than detected_at", lambda: event_trade(c, e10q, evidence=["finding:%d" % old]),
             "no finding or document from this event"),
        ]
        for name, fn, why in cases:
            e = refusal(fn)
            r.ok(f"origin_event: refused: {name}", e is not None and why in e, e)
        b = event_trade(c, e10q, evidence=ev)
        r.ok("origin_event: an analyzed redecide filing with a fresh finding passes",
             b["origin"] == "event" and c.prop(b["proposal_id"])["event_id"] == e10q, b)
        e = refusal(lambda: event_trade(c, e10q, evidence=ev))
        r.ok("origin_event: refused: a 2nd proposal from the event", e is not None and "already backs" in e, e)
        p = c.prop(b["proposal_id"])
        with c.led.connect() as conn:
            snapv = proposals.latest_snapshot(conn)
        rq = build(c, ["ANET"], origin={}, requote_of=p, rationale=p["rationale"], created_by="system",
                   snap_override=snapv)
        r.ok("origin_event: a Python requote of it passes", c.prop(rq["proposal_id"])["event_id"] == e10q, rq)
        b8 = event_trade(c, e8k, evidence=["document:%d" % c.doc_id(ACC_8K, "8-K:EX-99.1")])
        r.ok("origin_event: the event's own document counts as evidence", b8["legs"], b8)


# --- anti_flip ----------------------------------------------------------------------------

def case_anti_flip():
    with case() as c:
        c.snap()
        old = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T13:00:00Z")
        buy = owner_trade(c, ["ANET"], 1.0)
        c.at("2026-08-05T14:01:00Z")
        res = tap(c, buy["proposal_id"])
        r.ok("anti_flip: the buy is approved by the tap", res["ok"] and c.prop(buy["proposal_id"])["state"] == "approved", res)
        for lgr in c.legs(buy["proposal_id"]):       # the fill lands (the ledger producer)
            c.led.set_order_state(lgr["ref_id"], "filled")
        proposals.close_from_legs(c.led, buy["proposal_id"], c.now())
        r.eq("anti_flip: the buy ends executed", c.prop(buy["proposal_id"])["state"], "executed")
        new = c.finding(c.doc_id(ACC_10Q, "10-Q:I-1"), "2026-08-10T14:00:00Z")
        c.at("2026-08-15T14:00:00Z")                 # 10 days after the approval
        c.snap(positions={"ANET": 5, "CEG": 1, "SGOV": 11})
        # The owner's own request is the reason for an owner trade, so the rule never holds one back.
        # The event trades keep it.
        e = refusal(lambda: owner_trade(c, ["ANET"], 1.0, evidence=["finding:%d" % old]))
        r.ok("anti_flip: 10 days: an owner sell with only older evidence passes (the owner asked)", e is None, e)
        e10q, _ = _event_ids(c)
        queue(c)
        verdict(c, e10q, "weakened")
        doc = c.doc_id(ACC_10Q, "10-Q:I-2")
        e = refusal(lambda: event_trade(c, e10q, evidence=["document:%d" % doc]))
        r.ok("anti_flip: 10 days: an event sell with no finding after the approval is refused",
             e is not None and "was approved on 2026-08-05" in e, e)
        e = refusal(lambda: event_trade(c, e10q, evidence=["document:%d" % doc, "finding:%d" % new]))
        r.ok("anti_flip: 10 days: an event sell with a finding newer than the approval passes", e is None, e)
        c.at("2026-09-05T14:02:00Z")                 # 31 days after the approval
        c.snap(positions={"ANET": 5, "CEG": 1, "SGOV": 11})
        e = refusal(lambda: owner_trade(c, ["ANET"], 1.0, evidence=["finding:%d" % old]))
        r.ok("anti_flip: 31 days: no rule", e is None, e)


# --- origin_owner -------------------------------------------------------------------------

def _tool_ctx(c, role, turn_ids):
    turn = agent.TurnState()
    turn.start(chat_id=CHAT, owner_message_ids=turn_ids, started_at=c.now())
    return tools.ToolContext(role=role, runtime=None, secrets=None, led=c.led, cfg=c.cfg, turn=turn, box=c.box,
                             yf_price_fn=PX())


def case_origin_owner():
    with case() as c:
        c.snap()
        mid = c.owner_msg("buy more ANET")
        other = c.owner_msg("an older message")
        b = build(c, ["ANET"], origin={"owner_message_id": mid}, fraction=1.0, rationale="You asked.", evidence=[],
                  created_by="desk", role="desk", turn_owner_ids=[mid])
        r.ok("origin_owner: the desk role with an id of this turn passes",
             c.prop(b["proposal_id"])["owner_message_id"] == mid and b["origin"] == "owner", b)
        e = refusal(lambda: build(c, ["ANET"], origin={"owner_message_id": other}, fraction=1.0, rationale="x",
                                  evidence=[], created_by="desk", role="desk", turn_owner_ids=[mid]))
        r.ok("origin_owner: an id from another turn is refused", e is not None, e)
        e = refusal(lambda: build(c, ["ANET"], origin={"owner_message_id": mid}, fraction=1.0, rationale="x",
                                  evidence=[], created_by="analyst", role="analyst", turn_owner_ids=[mid]))
        r.ok("origin_owner: the analyst role is refused", e is not None, e)
        # The tools: the model passes only args. change/drift origins are Python's.
        desk = _tool_ctx(c, "desk", [mid])
        out = tools.t_propose_trade(desk, {"tickers": ["ANET"], "origin": {"owner_message_id": mid}, "fraction": 0.5,
                                           "rationale": "You asked.", "evidence": []})
        r.ok("origin_owner: the desk tool with an id of this turn passes", out["proposal_id"] and out["fraction"] == 0.5, out)
        for org in ({"python_origin": "change"}, {"python_origin": "drift"}, {"origin": "change"}, {"origin": "drift"},
                    {"change": 1}, {"drift": True}, {"parent_change_id": 1}):
            try:
                tools.t_propose_trade(desk, {"tickers": ["ANET"], "origin": org, "rationale": "x", "evidence": []})
                ok, msg = False, "no error"
            except tools.ToolError as e:
                ok, msg = True, str(e)
            r.ok(f"origin_owner: the tool refuses origin {org}", ok, msg)
        res = tools.call(desk, "propose_trade", {"tickers": ["ANET"], "origin": "drift", "rationale": "x", "evidence": []})
        r.ok("origin_owner: a string origin 'drift' is refused", res.get("is_error") is True, res)
        before = c.one("SELECT COUNT(*) n FROM proposals WHERE origin IN ('change','drift')")["n"]
        r.eq("origin_owner: no change or drift proposal came from a tool", before, 0)
        ana = _tool_ctx(c, "analyst", [mid])
        try:
            tools.t_propose_trade(ana, {"tickers": ["ANET"], "origin": {"owner_message_id": mid}, "fraction": 1.0,
                                        "rationale": "x", "evidence": []})
            ok = False
        except tools.ToolError:
            ok = True
        r.ok("origin_owner: the analyst tool with an owner id is refused", ok)
        wrong_turn = _tool_ctx(c, "desk", [other])
        try:
            tools.t_propose_trade(wrong_turn, {"tickers": ["ANET"], "origin": {"owner_message_id": mid}, "fraction": 1.0,
                                               "rationale": "x", "evidence": []})
            ok = False
        except tools.ToolError:
            ok = True
        r.ok("origin_owner: the tool refuses an id from another turn", ok)


# --- supersede ------------------------------------------------------------------------------

def case_supersede():
    with case() as c:
        c.snap(positions={"ANET": 2, "SGOV": 11})          # CEG not held: both names are under target
        old = owner_trade(c, ["ANET", "CEG"], 1.0)
        outbox.send_trade_card(c.led, c.box, c.led.connect, old)
        old_mid = c.prop(old["proposal_id"])["tg_message_id"]
        new = owner_trade(c, ["ANET"], 1.0)
        res = outbox.send_trade_card(c.led, c.box, c.led.connect, new)
        po = c.prop(old["proposal_id"])
        r.eq("supersede: the old one is superseded by the new one", (po["state"], po["superseded_by"]),
             ("superseded", new["proposal_id"]))
        r.eq("supersede: build_trade names it", new["superseded"], [old["proposal_id"]])
        legs = c.legs(old["proposal_id"])
        r.eq("supersede: the old legs (ANET and CEG) end skipped and finalized",
             sorted((l["ticker"], l["state"], l["finalized"]) for l in legs),
             [("ANET", "skipped", 1), ("CEG", "skipped", 1)])
        edits = [p for m, p in c.tg.calls if m == "editMessageReplyMarkup" and p.get("message_id") == old_mid]
        label = edits[-1]["reply_markup"]["inline_keyboard"][0][0]["text"] if edits else None
        r.eq("supersede: the old card's buttons say Replaced by #N", label, f"Replaced by #{new['proposal_id']}")
        t = tap(c, old["proposal_id"])
        r.eq("supersede: a tap on the old card answers Replaced by #N", t["answer"], f"Replaced by #{new['proposal_id']}")
        r.ok("supersede: the new card is sent", res["ok"], res)


# --- expiry ---------------------------------------------------------------------------------

def case_expiry():
    rows = [("2026-08-05T14:00:00Z", "2026-08-05T20:00:00Z", "2026-08-05 10:00 -> 16:00 ET"),
            ("2026-11-27T15:00:00Z", "2026-11-27T18:00:00Z", "2026-11-27 10:00 -> 13:00 ET (half day)"),
            ("2026-11-26T15:00:00Z", "2026-11-27T18:00:00Z", "2026-11-26 (holiday) -> 2026-11-27 13:00 ET"),
            ("2026-10-30T21:00:00Z", "2026-11-02T21:00:00Z", "Fri 2026-10-30 17:00 -> Mon 2026-11-02 16:00 ET")]
    with case() as c:
        for at, want, name in sorted(rows):
            c.at(at)
            c.snap()
            b = drift_trade(c, ["ANET"])
            r.eq(f"expiry: {name}", (b["expires_at"], c.prop(b["proposal_id"])["expires_at"]), (want, want))
            r.eq(f"expiry: {name}: legs carry the session date (G7)",
                 c.one("SELECT trade_date FROM orders WHERE proposal_id=?", (b["proposal_id"],))["trade_date"], want[:10])


# --- card -----------------------------------------------------------------------------------

def case_card():
    with case() as c:
        c.snap()
        b = owner_trade(c, ["ANET"], 1.0)
        p = c.prop(b["proposal_id"])
        with c.led.connect() as conn:
            msgs = notify.render_trade_card(proposals.trade_card_model(conn, b))
        txt = " ".join(msgs)
        plain = html.unescape(re.sub(r"<[^>]+>", "", txt))
        # The card is a short table, one line per order.
        r.ok("card: one short message", len(msgs) == 1 and len(plain) < 400, msgs)
        r.ok("card: the orders sit in a <pre> table", "<pre>" in txt, txt)
        for s in ("Buy  ANET    $200.00  15.0% → 25.0%", "Reply yes or tap Approve.", "Open until 4:00 PM ET."):
            r.ok(f"card: says {s!r}", s in plain, plain)
        btn = outbox.trade_buttons(p["id"], p["nonce"])[0]
        r.eq("card: Approve is style success", (btn[0]["text"], btn[0]["style"]), ("Approve", "success"))
        r.eq("card: Reject is style danger", (btn[1]["text"], btn[1]["style"]), ("Reject", "danger"))
        r.eq("card: callback_data p:<id>:<nonce>:a|r", (btn[0]["callback_data"], btn[1]["callback_data"]),
             (f"p:{p['id']}:{p['nonce']}:a", f"p:{p['id']}:{p['nonce']}:r"))
        big = outbox.trade_buttons(9_999_999_999, p["nonce"])[0]
        r.ok("card: callback_data < 64 bytes at a 10-digit id",
             all(len(x["callback_data"].encode()) < 64 for x in big), big)
        r.ok("card: nonce is 10 hex", re.fullmatch(r"[0-9a-f]{10}", p["nonce"] or "") is not None, p["nonce"])
        payload = json.loads(p["payload_json"])
        want = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        r.eq("card: payload_sha256 is SHA-256 of the canonical payload", p["payload_sha256"], want)
        res = outbox.send_trade_card(c.led, c.box, c.led.connect, b)
        sent = [prm for m, prm in c.tg.calls if m == "sendMessage"]
        r.ok("card: the sent card carries the two buttons on its last message",
             sent and sent[-1].get("reply_markup", {}).get("inline_keyboard") == outbox.trade_buttons(p["id"], p["nonce"]),
             sent[-1:] if sent else None)
        r.eq("card: tg_message_id is the last message", c.prop(p["id"])["tg_message_id"], res["message_id"])


# --- drift ----------------------------------------------------------------------------------

def case_drift():
    with case(at="2026-08-05T20:40:00Z") as c:
        c.snap(positions={"ANET": 2, "SGOV": 11})          # deployable $1,700; ANET 17.6%, CEG 0%
        ceg_owner = owner_trade(c, ["CEG"], 1.0)
        first = drift_trade(c, ["CEG"])
        r.eq("drift: the owner CEG one is superseded by the CEG drift one (same ticker)",
             c.prop(ceg_owner["proposal_id"])["state"], "superseded")
        p1 = c.prop(first["proposal_id"])
        r.eq("drift: origin drift, created_by monitor", (p1["origin"], p1["created_by"]), ("drift", "monitor"))
        second = drift_trade(c, ["ANET"])
        r.eq("drift: a new drift proposal supersedes the pending drift one",
             (c.prop(first["proposal_id"])["state"], c.prop(first["proposal_id"])["superseded_by"]),
             ("superseded", second["proposal_id"]))
        txt = html.unescape(re.sub(r"<[^>]+>", "", card_text(c, second)))
        r.ok("drift: the card is a rebalance with the weight now and the plan per leg",
             "Rebalance to the plan" in txt and "17.6% → 25.0%" in txt, txt)


# --- quote_source ---------------------------------------------------------------------------

def case_quote_source():
    with case() as c:
        full = rh_snap_file(positions={"ANET": 2, "CEG": 0.5, "SGOV": 11},
                            quotes={"ANET": 150.0, "CEG": 290.0, "SGOV": 100.0}, buying_power=300.0,
                            equity=1845.0, at="2026-08-05T13:35:00Z")
        for res in full["get_equity_quotes"]["data"]["results"]:
            if res["quote"]["symbol"] == "CEG":      # values only: a bid and ask around the last trade
                res["quote"]["bid_price"], res["quote"]["ask_price"] = "288.000000", "291.000000"
        execution.snapshot_commit(c.led, c.cfg, full, now_dt=_dt("2026-08-05T13:35:00Z"))
        part = rh_snap_file(positions={"ANET": 2, "CEG": 0.5, "SGOV": 11}, quotes={"ANET": 150.0},
                            buying_power=300.0, equity=1845.0, at="2026-08-05T13:50:00Z")
        execution.snapshot_commit(c.led, c.cfg, part, now_dt=_dt("2026-08-05T13:50:00Z"))
        ids = [x["id"] for x in c.q("SELECT id FROM broker_snapshots ORDER BY id")]
        newest = json.loads(c.one("SELECT quotes_json FROM broker_snapshots WHERE id=?", (ids[-1],))["quotes_json"])
        r.eq("quote_source: the newest row holds ANET only", sorted(newest), ["ANET"])
        px = PX()
        px.prices["CEG"] = 288.5
        b = owner_trade(c, ["CEG"], 1.0, yf_price_fn=px)
        lg = leg(b, "CEG")
        r.eq("quote_source: CEG comes from the older full row (< 60 min)", (lg["quote"], lg["quote_source"]),
             (290.0, f"snapshot:{ids[0]}"))
        r.eq("quote_source: quote_at_proposal is last_trade_price (not the 289.50 mid)",
             c.one("SELECT quote_at_proposal FROM orders WHERE proposal_id=?", (b["proposal_id"],))["quote_at_proposal"],
             290.0)
        c.at("2026-08-05T14:35:00Z")        # the full row is exactly 60 min old: not "less than 60"
        b = owner_trade(c, ["CEG"], 1.0, yf_price_fn=px)
        lg = leg(b, "CEG")
        r.eq("quote_source: at exactly 60 min the row is not < 60 min old: yfinance", (lg["quote"], lg["quote_source"]),
             (288.5, "yfinance"))
        c.at("2026-08-05T14:36:00Z")        # the full row is 61 min old
        b = owner_trade(c, ["CEG"], 1.0, yf_price_fn=px)
        lg = leg(b, "CEG")
        r.eq("quote_source: at 61 min CEG comes from yfinance", (lg["quote"], lg["quote_source"]), (288.5, "yfinance"))
        r.eq("quote_source: quote_at_proposal is the yfinance price",
             c.one("SELECT quote_at_proposal FROM orders WHERE proposal_id=?", (b["proposal_id"],))["quote_at_proposal"],
             288.5)


# --- verdict_table ----------------------------------------------------------------------------

def _level_event(c, ticker, level, price):
    with c.led.connect() as conn:
        levels.upsert_level(conn, ticker, level, price, c.now(), armed=1)
        res = levels.check_levels(conn, now_dt=c.now_dt(), yf_price_fn=PX())
    got = [e for e in res["events"] if c.one("SELECT detail_json FROM events WHERE id=?", (e,))
           and json.loads(c.one("SELECT detail_json FROM events WHERE id=?", (e,))["detail_json"])["level"] == level]
    return got[0] if got else None


def case_verdict_table():
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()                                      # ANET 15% vs 25% target
        e10q, e8k = _event_ids(c)
        bb = _level_event(c, "ANET", "buy_below", 155.0)
        en = _level_event(c, "ANET", "entry", 155.0)
        r.ok("verdict_table: check_levels made the buy_below and entry events", bb and en, (bb, en))
        queue(c)
        f = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T14:31:00Z")
        ev = ["finding:%d" % f]
        e = refusal(lambda: event_trade(c, e10q, evidence=ev))
        r.ok("verdict_table: no recorded verdict -> refused", e is not None and "queued" in e, e)
        verdict(c, bb, "intact")
        b = event_trade(c, bb, evidence=ev, fraction=0.25)
        r.eq("verdict_table: price_level buy_below + intact -> buy, fraction 1.0 (a passed 0.25 is ignored)",
             (b["fraction"], leg(b, "ANET")["side"], leg(b, "ANET")["dollars"]), (1.0, "buy", 200.0))
        verdict(c, e10q, "strengthened")
        b = event_trade(c, e10q, evidence=ev, fraction=1.0)
        r.eq("verdict_table: filing + strengthened -> buy, fraction 0.5 (a passed 1.0 is ignored)",
             (b["fraction"], leg(b, "ANET")["side"], leg(b, "ANET")["dollars"]), (0.5, "buy", 100.0))
        verdict(c, e8k, "broken")
        e = refusal(lambda: event_trade(c, e8k, evidence=ev))
        r.ok("verdict_table: broken -> refused with 'propose drop_company'", e is not None and "propose drop_company" in e, e)
        verdict(c, en, "weakened")
        e = refusal(lambda: event_trade(c, en, evidence=ev))
        r.ok("verdict_table: weakened below target -> refused", e is not None and "not above its target" in e, e)
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        e10q, e8k = _event_ids(c)
        queue(c)
        f = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T14:31:00Z")
        verdict(c, e10q, "intact")
        e = refusal(lambda: event_trade(c, e10q, evidence=["finding:%d" % f]))
        r.ok("verdict_table: filing + intact -> refused", e is not None and "intact" in e, e)
        verdict(c, e8k, "strengthened")
        b = event_trade(c, e8k, evidence=["finding:%d" % f])
        r.eq("verdict_table: earnings + strengthened -> buy, fraction 0.5", (b["fraction"], leg(b, "ANET")["side"]),
             (0.5, "buy"))
    with case(at="2026-08-05T14:30:00Z") as c:
        # ANET 3.777778 sh at $150: $566.67 of $2,266.67, at its 25% target.
        c.snap(positions={"ANET": 3.777778, "CEG": 1, "SGOV": 11})
        e10q, _ = _event_ids(c)
        queue(c)
        f = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T14:31:00Z")
        verdict(c, e10q, "weakened")
        e = refusal(lambda: event_trade(c, e10q, evidence=["finding:%d" % f]))
        r.ok("verdict_table: weakened at target -> refused",
             e is not None and ("not above its target" in e or "within $5.00" in e), e)
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap(positions={"ANET": 5, "CEG": 1, "SGOV": 11})   # above target: T $612.50 of $2,450
        e10q, _ = _event_ids(c)
        ta = _level_event(c, "ANET", "trim_above", 150.0)
        queue(c)
        f = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T14:31:00Z")
        verdict(c, e10q, "weakened")
        b = event_trade(c, e10q, evidence=["finding:%d" % f], fraction=0.25)
        lg = leg(b, "ANET")
        r.ok("verdict_table: weakened above target -> sell toward target, fraction 1.0",
             b["fraction"] == 1.0 and lg["side"] == "sell" and near(lg["quantity"], 0.916667), (b["fraction"], lg))
        verdict(c, ta, "strengthened")
        b = event_trade(c, ta, evidence=["finding:%d" % f])
        lg = leg(b, "ANET")
        r.ok("verdict_table: price_level trim_above + any verdict above target -> sell, fraction 1.0",
             b["fraction"] == 1.0 and lg["side"] == "sell" and near(lg["quantity"], 0.916667), (b["fraction"], lg))


# --- desk_news --------------------------------------------------------------------------------

def _desk_news_event(c, pub_age: timedelta):
    """A desk news event by the real chain: feed -> ingest -> store_fetched -> log_news_event."""
    now_dt = c.now_dt()
    feed = copy.deepcopy(fx("yf_news")["news"][:1])
    feed[0]["providerPublishTime"] = int((now_dt - pub_age).timestamp())      # a VALUE
    with c.led.connect() as conn:
        news.ingest(conn, ["ANET"], now=c.now(), fetch_fn=lambda t, lim: fetch_news_items(
            t, lim, search_fn=lambda q, n: feed if q == "ANET" else [], ticker_news_fn=lambda q, n: []))
        link = feed[0]["link"]
        parts = urllib.parse.urlsplit(link)
        path = parts.path + (("?" + parts.query) if parts.query else "")
        conn_fake = FakeConn().add("69.147.88.8", path, 200, fx_bytes("ex991"), HTML_CT)
        doc = documents.store_fetched(conn, link, kind="news", ticker="ANET", now=c.now(),
                                      resolver=FakeResolver({parts.hostname: ["69.147.88.8"]}), connector=conn_fake)
        eid = news.log_news_event(conn, ticker="ANET", document_id=doc, now=c.now())
    queue(c)
    verdict(c, eid, "strengthened")
    return eid, doc, c.one("SELECT url FROM documents WHERE id=?", (doc,))["url"]


def case_desk_news():
    with case(at="2026-08-05T15:00:00Z") as c:
        c.snap()
        eid, doc, url = _desk_news_event(c, timedelta(days=1))
        r.eq("desk_news: log_news_event made a desk event", c.one("SELECT created_by, type FROM events WHERE id=?", (eid,)),
             {"created_by": "desk", "type": "news"})
        b = event_trade(c, eid, evidence=["document:%d" % doc])
        r.ok("desk_news: a 1-day-old feed date backs a trade", b["legs"], b)
        txt = html.unescape(re.sub(r"<[^>]+>", "", card_text(c, b)))
        r.ok("desk_news: the card names the desk's source URL", "Source: " + url in txt, txt)
    with case(at="2026-08-05T15:00:00Z") as c:
        c.snap()
        eid, doc, _ = _desk_news_event(c, timedelta(days=6, hours=23))
        c.at("2026-08-06T16:00:00Z")      # the feed date is now 8 days old
        c.snap()
        e = refusal(lambda: event_trade(c, eid, evidence=["document:%d" % doc]))
        r.ok("desk_news: 8 days -> refused", e is not None and "7 days" in e, e)
    with case(at="2026-08-05T15:00:00Z") as c:
        c.snap()
        eid, doc, _ = _desk_news_event(c, timedelta(days=1))
        with c.led.connect() as conn:     # a VALUE: the feed gave no date
            conn.execute("UPDATE news_items SET published_at=NULL WHERE document_id=?", (doc,))
        e = refusal(lambda: event_trade(c, eid, evidence=["document:%d" % doc]))
        r.ok("desk_news: a NULL published_at -> refused", e is not None and "7 days" in e, e)


# --- owner_quote ------------------------------------------------------------------------------

def case_owner_quote():
    with case(at="2026-08-05T19:15:00Z") as c:
        c.snap()
        text = "add to ANET a bit, it's under my buy-below & cheap"
        mid = c.owner_msg(text, at="2026-08-05T19:10:00Z")
        b = owner_trade(c, ["ANET"], 0.5, mid=mid)
        txt = html.unescape(re.sub(r"<[^>]+>", "", card_text(c, b)))
        r.ok("owner_quote: the card quotes the owner message word for word with its time",
             f"You asked: '{text}' (3:10 PM)" in txt, txt)


# --- leg_end ----------------------------------------------------------------------------------

def case_leg_end():
    with case() as c:
        c.snap()
        pe = drift_trade(c, ["ANET"])
        with c.led.transaction() as conn:
            moved = proposals.expire_due(conn, _dt("2026-08-05T20:00:00Z"))
        r.ok("leg_end: expire_due moves the pending one", [m["id"] for m in moved] == [pe["proposal_id"]], moved)
        r.eq("leg_end: expire -> legs expired, finalized",
             [(l["state"], l["finalized"]) for l in c.legs(pe["proposal_id"])], [("expired", 1)])
        s1 = owner_trade(c, ["ANET"], 1.0)
        owner_trade(c, ["ANET"], 0.5)
        r.eq("leg_end: supersede -> legs skipped, finalized",
             (c.prop(s1["proposal_id"])["state"], [(l["state"], l["finalized"]) for l in c.legs(s1["proposal_id"])]),
             ("superseded", [("skipped", 1)]))
        w = owner_trade(c, ["ANET"], 1.0)
        with c.led.transaction() as conn:
            ok = proposals.withdraw(conn, w["proposal_id"], created_by="desk", now=c.now())
        r.eq("leg_end: withdraw -> legs skipped, finalized",
             (ok, c.prop(w["proposal_id"])["state"], [(l["state"], l["finalized"]) for l in c.legs(w["proposal_id"])]),
             (True, "withdrawn", [("skipped", 1)]))
    with case() as c:
        c.snap()
        rq = owner_trade(c, ["ANET"], 1.0)
        tap(c, rq["proposal_id"])
        prep = execution.exec_prepare(c.led, c.cfg, rq["proposal_id"], now_dt=c.now_dt())
        r.ok("leg_end: exec-prepare moves it to executing", prep["ok"] and c.prop(rq["proposal_id"])["state"] == "executing",
             prep)
        with c.led.transaction() as conn:
            ok = proposals.requote_move(conn, rq["proposal_id"])
        r.eq("leg_end: requote -> legs requoted, finalized",
             (ok, c.prop(rq["proposal_id"])["state"], [(l["state"], l["finalized"]) for l in c.legs(rq["proposal_id"])]),
             (True, "requoted", [("requoted", 1)]))
        with c.led.transaction() as conn:
            again = proposals.requote_move(conn, rq["proposal_id"])
        r.eq("leg_end: a requote changes no row that left executing", again, False)
        pa = owner_trade(c, ["ANET"], 1.0)
        with c.led.transaction() as conn:
            pend = proposals.requote_move(conn, pa["proposal_id"])
        r.eq("leg_end: a requote of a pending proposal changes nothing",
             (pend, c.prop(pa["proposal_id"])["state"], [l["state"] for l in c.legs(pa["proposal_id"])]),
             (False, "pending", ["proposed"]))
        c.at("2026-08-05T14:02:00Z")
        tap(c, pa["proposal_id"])
        with c.led.transaction() as conn:
            moved = proposals.expire_due(conn, _dt("2026-08-05T20:00:01Z"))
            sup = proposals.end_pending(conn, pa["proposal_id"], "superseded", c.now(), superseded_by=999)
        p = c.prop(pa["proposal_id"])
        r.eq("leg_end: an expire or a supersede changes no row that left pending",
             (pa["proposal_id"] in [m["id"] for m in moved], sup, p["state"], p["superseded_by"],
              [(l["state"], l["finalized"]) for l in c.legs(pa["proposal_id"])]),
             (False, False, "approved", None, [("approved", 0)]))


# --- requote_copy ---------------------------------------------------------------------------

def _requote(c, pid, moved_quotes):
    """Tap Approve, run exec-prepare and the sells exec-check on moved quotes, then build the requote."""
    tap(c, pid)
    prep = execution.exec_prepare(c.led, c.cfg, pid, now_dt=c.now_dt())
    assert prep["ok"], prep
    job = c.one("SELECT id FROM broker_jobs WHERE proposal_id=? AND kind='execute'", (pid,))["id"]
    with c.led.connect() as conn:     # run_broker.py claims the job
        conn.execute("UPDATE broker_jobs SET status='running', started_at=? WHERE id=? AND status='queued'",
                     (c.now(), job))
    prev = {k: os.environ.get(k) for k in ("QUIVER_BROKER_PROPOSAL", "QUIVER_BROKER_JOB")}
    os.environ["QUIVER_BROKER_PROPOSAL"], os.environ["QUIVER_BROKER_JOB"] = str(pid), str(job)
    try:
        f = rh_snap_file(positions={"ANET": 2, "CEG": 1, "SGOV": 11}, quotes=moved_quotes, buying_power=300.0,
                         equity=2000.0, at=c.now())
        chk = execution.exec_check(c.led, c.cfg, pid, "sells", f, now_dt=c.now_dt())
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    snap_id = c.one("SELECT id FROM broker_snapshots ORDER BY id DESC LIMIT 1")["id"]
    res = execution.build_requote(c.led, c.cfg, pid, now_dt=c.now_dt(), yf_price_fn=PX())
    return chk, res, snap_id


FIELDS = ("origin", "event_id", "owner_message_id", "parent_change_id", "rationale", "evidence_json")


def case_requote_copy():
    moved = {"ANET": 155.0, "CEG": 300.0, "SGOV": 100.0}
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        e10q, _ = _event_ids(c)
        queue(c)
        f = c.finding(c.doc_id(ACC_10Q, "10-Q:I-2"), "2026-08-05T14:31:00Z")
        verdict(c, e10q, "strengthened")
        b = event_trade(c, e10q, evidence=["finding:%d" % f])
        old = c.prop(b["proposal_id"])
        c.at("2026-08-05T14:32:00Z")
        chk, res, snap_id = _requote(c, b["proposal_id"], moved)
        r.eq("requote_copy: exec-check requotes a 3.3% move", chk.get("action"), "requote")
        new = c.prop(res["new"]["proposal_id"]) if res and res.get("new") else None
        r.ok("requote_copy: event origin: a new proposal is built", new is not None, res)
        if new:
            r.eq("requote_copy: event origin: copies origin, event_id, owner_message_id, parent_change_id, "
                 "rationale and evidence", {k: new[k] for k in FIELDS}, {k: old[k] for k in FIELDS})
            lg = res["new"]["legs"][0]
            # The exec-check snapshot: ANET 2 at $155 -> deployable $2,010, T $502.50, gap $192.50 x 0.5.
            r.eq("requote_copy: sizes from the exec-check snapshot",
                 (lg["quote"], lg["quote_source"], lg["dollars"]), (155.0, f"snapshot:{snap_id}", 96.25))
            r.eq("requote_copy: skips the origin checks (the event already backs a proposal)", new["event_id"], e10q)
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        b = owner_trade(c, ["ANET"], 1.0, text="top up ANET")
        old = c.prop(b["proposal_id"])
        c.at("2026-08-05T14:32:00Z")
        chk, res, snap_id = _requote(c, b["proposal_id"], moved)
        new = c.prop(res["new"]["proposal_id"]) if res and res.get("new") else None
        r.ok("requote_copy: owner origin: a new proposal is built", new is not None, res)
        if new:
            r.eq("requote_copy: owner origin: copies the six fields", {k: new[k] for k in FIELDS},
                 {k: old[k] for k in FIELDS})
            r.eq("requote_copy: owner origin: sized from the exec-check snapshot",
                 (res["new"]["legs"][0]["quote"], res["new"]["legs"][0]["dollars"]), (155.0, 192.5))
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        with c.led.transaction() as conn:
            ch = proposals.build_change(conn, c.cfg, change={"kind": "set_weights", "changes": [
                {"ticker": "ANET", "target_weight": 30}, {"ticker": "SGOV", "target_weight": 55}]},
                rationale="More networking.", evidence=[], created_by="desk")
        conf = tap(c, ch["proposal_id"])
        fu = conf["cards"][0] if conf.get("cards") else None
        r.ok("requote_copy: change origin: the Confirm built a follow-up", fu is not None, conf)
        if fu:
            old = c.prop(fu)
            c.at("2026-08-05T14:32:00Z")
            chk, res, snap_id = _requote(c, fu, moved)
            new = c.prop(res["new"]["proposal_id"]) if res and res.get("new") else None
            r.ok("requote_copy: change origin: copies parent_change_id and the rest",
                 new is not None and {k: new[k] for k in FIELDS} == {k: old[k] for k in FIELDS}
                 and new["parent_change_id"] == ch["proposal_id"], (new, old))


# --- owner_sized: the plan follows the owner's trade ---------------------------------

# Cash is $1,160 (58% of $2,000) and the plan keeps 60% in cash, so the plan's cash rule
# leaves no money for any buy. ANET 3.4 sh at $150 is $510 (25.5%, plan 25%), CEG 1.1 sh at
# $300 is $330 (16.5%, plan 15%).
SIZED = {"positions": {"ANET": 3.4, "CEG": 1.1}, "buying_power": 1160.0, "equity": 2000.0}


def sized(c, orders, fund_from=None, mid=None, **kw):
    if mid is None:
        mid = c.owner_msg("buy more ANET please")
    return build(c, [], origin={"owner_message_id": mid}, rationale="You asked for more.", evidence=[],
                 created_by="desk", role="desk", turn_owner_ids=[mid], orders=orders, fund_from=fund_from, **kw)


def fill_all(c, pid, only=None):
    """The fills land (the ledger producer), then the job closes the proposal."""
    for lgr in c.legs(pid):
        if only is None or lgr["ticker"] in only:
            c.led.set_order_state(lgr["ref_id"], "filled")
    return proposals.close_from_legs(c.led, pid, c.now())


def book_of(c):
    return {x["ticker"]: (x["target_weight"], x["status"]) for x in
            c.q("SELECT ticker, target_weight, status FROM target_portfolio WHERE goal_id=?", (c.gid(),))}


def case_owner_sized():
    with case() as c:
        # ANET is under its plan (3.2 sh = 24%) and cash is $1,190 (59.5%, plan 60%): a plan-rule buy
        # finds no cash, and the refusal says so.
        c.snap(positions={"ANET": 3.2, "CEG": 1.1}, buying_power=1190.0, equity=2000.0)
        e = refusal(lambda: drift_trade(c, ["ANET"]))
        r.ok("owner_sized: repro: the plan's cash rule leaves no money, and the reason names the cash",
             e is not None and "no cash to spend" in e and "$1,190.00" in e and "60% of the account" in e, e)
        b0 = sized(c, [{"ticker": "ANET", "buy_dollars": 10}])
        r.eq("owner_sized: the owner's $10 buy goes through; it stays under the plan, so the plan does not move",
             (leg(b0, "ANET")["dollars"], b0["plan"]), (10.0, None))
        c.snap(**SIZED)
        # The owner's sized buy goes through, and the plan follows it.
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 80}])
        lg = leg(b, "ANET")
        r.eq("owner_sized: buy $80 of ANET -> one $80 buy leg", (len(b["legs"]), lg["side"], lg["dollars"]),
             (1, "buy", 80.0))
        r.eq("owner_sized: the money rule is the owner's", b["money_rule"], "owner")
        r.eq("owner_sized: the plan moves ANET to its weight after the buy, cash takes the difference",
             b["plan"], {"changes": [{"ticker": "ANET", "from": 25.0, "target_weight": 29.5, "exit": False}],
                         "cash": {"ticker": "SGOV", "from": 60.0, "target_weight": 55.5}})
        r.eq("owner_sized: the cash before and after", b["cash"], {"before": 1160.0, "after": 1080.0})
        r.eq("owner_sized: the plan does not move before the tap", book_of(c)["ANET"], (25.0, "active"))
        txt = html.unescape(re.sub(r"<[^>]+>", "", card_text(c, b)))
        for want in ("Buy  ANET     $80.00  25.5% → 29.5%",
                     "When it fills, the plan moves: ANET 25.0% → 29.5%, cash 60.0% → 55.5%.",
                     "Cash $1,160.00 → $1,080.00"):
            r.ok(f"owner_sized: the card says {want!r}", want in txt, txt)
        r.ok("owner_sized: the card does not call 29.5% the plan before the tap", "(plan 29.5%)" not in txt, txt)
        res = tap(c, b["proposal_id"])
        r.ok("owner_sized: Approve is ok", res["ok"] and c.prop(b["proposal_id"])["state"] == "approved", res)
        r.eq("owner_sized: Approve alone does not move the plan (nothing is placed yet)",
             (book_of(c)["ANET"][0], book_of(c)["SGOV"][0]), (25.0, 60.0))
        fill_all(c, b["proposal_id"])
        bk = book_of(c)
        r.eq("owner_sized: the fill moves the plan with the order", (bk["ANET"][0], bk["SGOV"][0]), (29.5, 55.5))
        fill_all(c, b["proposal_id"])
        r.eq("owner_sized: a second close moves nothing more", (book_of(c)["ANET"][0], book_of(c)["SGOV"][0]),
             (29.5, 55.5))
        r.eq("owner_sized: the book still sums to 100",
             round(sum(w for w, st in bk.values() if st == "active"), 6), 100.0)
        log = c.q("SELECT ticker, from_value, to_value FROM strategy_change_log WHERE trigger='owner_trade' "
                  "ORDER BY ticker")
        r.eq("owner_sized: the change log names the card", [(x["ticker"], x["from_value"], x["to_value"]) for x in log],
             [("ANET", "25.0", "29.5"), ("SGOV", "60.0", "55.5")])
        r.eq("owner_sized: the execute job is queued",
             c.one("SELECT COUNT(*) n FROM broker_jobs WHERE kind='execute' AND proposal_id=?",
                   (b["proposal_id"],))["n"], 1)
    with case() as c:
        c.snap(**SIZED)
        b = sized(c, [{"ticker": "CEG", "sell_all": True}])
        tap(c, b["proposal_id"])
        proposals.close_from_legs(c.led, b["proposal_id"], c.now())      # nothing was placed
        r.eq("owner_sized: an approved card that sends nothing leaves the plan as it was",
             (c.prop(b["proposal_id"])["state"], book_of(c)["CEG"], book_of(c)["SGOV"][0],
              c.one("SELECT status FROM companies WHERE ticker='CEG'")["status"]),
             ("failed", (15.0, "active"), 60.0, "holding"))
    with case() as c:
        c.snap(**SIZED)
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 80}])
        res = tap(c, b["proposal_id"], action="r")
        r.ok("owner_sized: Reject leaves the plan as it was", res["ok"] and book_of(c)["ANET"] == (25.0, "active")
             and book_of(c)["SGOV"][0] == 60.0, (res, book_of(c)))
    with case() as c:
        c.snap(**SIZED)
        b = sized(c, [{"ticker": "ANET", "target_weight": 29}])
        r.eq("owner_sized: target_weight 29% -> a buy of $70 (29% of $2,000 less $510)", leg(b, "ANET")["dollars"],
             70.0)
        b = sized(c, [{"ticker": "CEG", "sell_dollars": 100}])
        lg = leg(b, "CEG")
        r.ok("owner_sized: sell $100 of CEG -> 0.333333 sh", lg["side"] == "sell" and near(lg["quantity"], 0.333333),
             lg)
        r.eq("owner_sized: a sale lowers the plan to the weight after it; cash takes the rest",
             (b["plan"]["changes"][0]["target_weight"], b["plan"]["cash"]["target_weight"]), (11.5, 63.5))
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 20}])
        r.eq("owner_sized: a buy past the plan raises it to the weight after the buy (25.5% + $20 = 26.5%)",
             b["plan"]["changes"][0]["target_weight"], 26.5)
        b = sized(c, [{"ticker": "CEG", "sell_all": True}])
        r.eq("owner_sized: sell_all sells the whole position and takes it out of the plan",
             (leg(b, "CEG")["quantity"], b["plan"]["changes"][0]["exit"], b["plan"]["changes"][0]["target_weight"]),
             (1.1, True, 0.0))
        res = tap(c, b["proposal_id"])
        fill_all(c, b["proposal_id"])
        r.eq("owner_sized: a filled sell_all: CEG leaves the plan and cash takes its 15%",
             (book_of(c)["CEG"], book_of(c)["SGOV"][0]), ((0.0, "exiting"), 75.0))
        r.eq("owner_sized: sell_all drops the company", c.one("SELECT status FROM companies WHERE ticker='CEG'")["status"],
             "dropped")
    with case() as c:
        c.snap(**SIZED)
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 80}], fund_from=["CEG"])
        sl = leg(b, "CEG")
        r.ok("owner_sized: fund_from CEG sells about $80 of CEG", sl and sl["side"] == "sell"
             and near(sl["quantity"] * sl["quote"], 80.0, 0.01), sl)
        r.eq("owner_sized: fund_from: the sells go first", [l["ticker"] for l in b["legs"]], ["CEG", "ANET"])
        r.eq("owner_sized: fund_from: the plan moves both names, cash nets out",
             (b["plan"]["changes"], b["plan"]["cash"]["target_weight"]),
             ([{"ticker": "CEG", "from": 15.0, "target_weight": 12.5, "exit": False},
               {"ticker": "ANET", "from": 25.0, "target_weight": 29.5, "exit": False}], 58.0))
        tap(c, b["proposal_id"])
        for lgr in c.legs(b["proposal_id"]):      # the CEG sale fills; the ANET buy is never placed
            if lgr["ticker"] == "CEG":
                c.led.set_order_state(lgr["ref_id"], "filled")
        proposals.close_from_legs(c.led, b["proposal_id"], c.now())
        r.eq("owner_sized: a partial fill moves the plan for the filled name only; cash takes its part",
             (c.prop(b["proposal_id"])["state"], book_of(c)["CEG"][0], book_of(c)["ANET"][0], book_of(c)["SGOV"][0]),
             ("partially_executed", 12.5, 25.0, 62.5))
    with case() as c:
        c.snap(**SIZED)
        rows = [("over the per-name limit", [{"ticker": "ANET", "buy_dollars": 100}],
                 "over the 30% limit per name. The most it can take now is about $90.00 more"),
                ("under the minimum", [{"ticker": "ANET", "buy_dollars": 3}], "under the $5.00 minimum"),
                ("the cash sleeve", [{"ticker": "SGOV", "buy_dollars": 50}], "cash sleeve"),
                ("not in the plan", [{"ticker": "TSM", "buy_dollars": 50}], "not in the book; propose add_company"),
                ("two sizes", [{"ticker": "ANET", "buy_dollars": 50, "target_weight": 28}], "exactly one of"),
                ("a target over the limit", [{"ticker": "ANET", "target_weight": 31}], "over the 30% limit")]
        for name, orders, want in rows:
            e = refusal(lambda: sized(c, orders))
            r.ok(f"owner_sized: refused: {name}", e is not None and want in e, e)
        mid = c.owner_msg("buy ANET")
        e = refusal(lambda: build(c, [], origin={"event_id": 1}, rationale="x", evidence=[], created_by="analyst",
                                  role="analyst", orders=[{"ticker": "ANET", "buy_dollars": 50}]))
        r.ok("owner_sized: an event trade takes no sized order", e is not None and "owner" in e, e)
        e = refusal(lambda: build(c, [], origin={"owner_message_id": mid}, rationale="x", evidence=[], created_by="desk",
                                  role="desk", turn_owner_ids=[mid + 1], orders=[{"ticker": "ANET", "buy_dollars": 50}]))
        r.ok("owner_sized: a message from another turn is refused", e is not None and "not part of this turn" in e, e)
        c.root.kill.write_text("stop")
        e = refusal(lambda: sized(c, [{"ticker": "ANET", "buy_dollars": 50}]))
        r.ok("owner_sized: KILL still refuses a sized owner trade", e is not None and "KILL" in e, e)
        c.root.kill.unlink()
        c.led.set_holding_status(c.gid(), "CEG", "exiting", c.now())
        e = refusal(lambda: sized(c, [{"ticker": "CEG", "buy_dollars": 50}]))
        r.ok("owner_sized: a buy of a name on its way out asks to add it back first",
             e is not None and "on its way out" in e and "add_company" in e, e)
    with case() as c:
        c.snap(**SIZED)
        b = sized(c, [{"ticker": "CEG", "target_weight": 0}])
        r.eq("owner_sized: target_weight 0 sells all and takes the name out",
             (leg(b, "CEG")["quantity"], b["plan"]["changes"][0]["exit"]), (1.1, True))
        for name, order, want in (("0 and a size", {"ticker": "CEG", "target_weight": 0, "sell_dollars": 50},
                                   "exactly one of"),
                                  ("sell_all as a string", {"ticker": "CEG", "sell_all": "false"}, "sell_all is true"),
                                  ("a fraction over 1", {"ticker": "CEG", "sell_fraction": 1.5}, "at most 1")):
            e = refusal(lambda: sized(c, [order]))
            r.ok(f"owner_sized: refused: {name}", e is not None and want in e, e)
        b = sized(c, [{"ticker": "CEG", "sell_fraction": 0.5}])
        r.ok("owner_sized: sell_fraction 0.5 sells half the holding (0.55 sh)", near(leg(b, "CEG")["quantity"], 0.55), b)
        r.eq("owner_sized: sell_all false counts as left out", refusal(lambda: sized(
            c, [{"ticker": "ANET", "buy_dollars": 20, "sell_all": False}])), None)
    with case() as c:
        c.snap(positions={"ANET": 4.4, "CEG": 1.1}, buying_power=1010.0, equity=2000.0)   # ANET 33%, cap 30%
        b = sized(c, [{"ticker": "ANET", "sell_dollars": 20}])
        r.ok("owner_sized: a sale of a name over the limit is never held to the limit",
             leg(b, "ANET") and leg(b, "ANET")["side"] == "sell", b)
    with case() as c:
        c.snap(positions={"ANET": 2, "CEG": 1}, buying_power=50.0, equity=950.0)
        e = refusal(lambda: sized(c, [{"ticker": "CEG", "buy_dollars": 60}]))
        r.ok("owner_sized: not enough cash: the refusal gives the numbers and the way out",
             e is not None and "need $60.00, but $45.00 can be spent" in e and "fund_from" in e, e)
    with case() as c:
        c.snap(**SIZED)
        before = c.one("SELECT COUNT(*) n FROM proposals")["n"]
        mid = c.owner_msg("what if we bought $80 of ANET?")
        pv = proposals.preview_trade(c.led, c.cfg, tickers=[], origin={"owner_message_id": mid}, rationale="x",
                                     evidence=[], created_by="desk", role="desk", turn_owner_ids=[mid],
                                     orders=[{"ticker": "ANET", "buy_dollars": 80}], yf_price_fn=PX())
        r.eq("owner_sized: preview: the same plan as the card", pv["plan"]["changes"][0]["target_weight"], 29.5)
        r.eq("owner_sized: preview: nothing is written",
             (c.one("SELECT COUNT(*) n FROM proposals")["n"], c.one("SELECT COUNT(*) n FROM orders WHERE "
                                                                   "state='proposed'")["n"]), (before, 0))
        r.ok("owner_sized: preview: no proposal id", "proposal_id" not in pv, pv.keys())
    with case() as c:
        c.snap(**SIZED)
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 80}])
        with c.led.connect() as conn:          # a hard cash floor set after the card was made
            desk_settings.write(conn, "cash_floor_pct", 58.0, c.now(), None)
        res = tap(c, b["proposal_id"])
        p = c.prop(b["proposal_id"])
        r.ok("owner_sized: a plan that fails its check at the tap sends nothing",
             not res["ok"] and p["state"] == "failed" and "cash floor" in res["messages"][0], (res, p["state"]))
        r.eq("owner_sized: ... and its legs end skipped, the plan unchanged, no execute job",
             ([l["state"] for l in c.legs(b["proposal_id"])], book_of(c)["ANET"][0],
              c.one("SELECT COUNT(*) n FROM broker_jobs WHERE kind='execute'")["n"]), (["skipped"], 25.0, 0))
    with case() as c:
        c.snap(**SIZED)
        b = owner_trade(c, ["ANET", "CEG"], 1.0)
        r.eq("owner_sized: an owner trade toward the plan keeps the plan (no plan on the card)", b["plan"], None)
        r.eq("owner_sized: ... and may spend the plan's cash (the owner's money rule)", b["money_rule"], "owner")


def case_owner_sized_requote():
    """A requote keeps the owner's size when ANET moves 3.3% before the check."""
    moved = {"ANET": 155.0, "CEG": 300.0, "SGOV": 100.0}
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 20}])
        r.eq("owner_sized_requote: a $20 buy under the plan moves no plan", (leg(b, "ANET")["dollars"], b["plan"]),
             (20.0, None))
        c.at("2026-08-05T14:32:00Z")
        chk, res, _snap = _requote(c, b["proposal_id"], moved)
        new = res["new"] if res else None
        r.ok("owner_sized_requote: the 3.3% move requotes", chk.get("action") == "requote" and new, (chk, res))
        if new:
            r.eq("owner_sized_requote: the new card still buys $20 (not the $192.50 to the plan)",
                 [(l["ticker"], l["side"], l.get("dollars")) for l in new["legs"]], [("ANET", "buy", 20.0)])
            p = json.loads(c.prop(new["proposal_id"])["payload_json"])
            r.eq("owner_sized_requote: it stays sized, under the owner's money rule", (p["sized"], p["money_rule"]),
                 (True, "owner"))
    with case(at="2026-08-05T14:30:00Z") as c:
        c.snap()
        c.at("2026-08-05T14:32:00Z")
        b2 = sized(c, [{"ticker": "ANET", "target_weight": 28}])   # 15% -> 28%, past the 25% plan
        chk, res, _snap = _requote(c, b2["proposal_id"], moved)
        new = res["new"] if res else None
        if new:
            p = json.loads(c.prop(new["proposal_id"])["payload_json"])
            r.eq("owner_sized_requote: the requote keeps the dollars and carries the plan move",
                 ([l.get("dollars") for l in new["legs"]], (p.get("plan") or {}).get("changes", [{}])[0].get("target_weight")),
                 ([leg(b2, "ANET")["dollars"]], b2["plan"]["changes"][0]["target_weight"]))
            r.eq("owner_sized_requote: the plan has not moved yet", book_of(c)["ANET"][0], 25.0)
        else:
            r.ok("owner_sized_requote: the 3.3% move requotes the sized card", False, (chk, res))


def case_order_types():
    """Owner limit and stop orders: whole shares, the owner's prices, day or till cancelled.

    ANET $150, CEG $300; ANET 1 and CEG 1.1 shares, $1,160 cash, so ANET has room under the 30%
    limit per name.
    """
    with case() as c:
        c.snap(positions={"ANET": 1.0, "CEG": 1.1}, buying_power=1160.0, equity=1640.0)
        b = sized(c, [{"ticker": "ANET", "buy_dollars": 300, "type": "limit", "limit_price": 145}])
        lg = leg(b, "ANET")
        r.eq("order_types: $300 at a $145 limit buys 2 whole shares, reserving $290, good for the day",
             (lg["quantity"], lg["dollars"], lg["type"], lg["limit_price"], lg["time_in_force"]),
             (2.0, 290.0, "limit", 145.0, "gfd"))
        r.eq("order_types: the order row holds the type, the price and the time in force",
             c.one("SELECT type, quantity, limit_price, time_in_force FROM orders WHERE proposal_id=?",
                   (b["proposal_id"],)), {"type": "limit", "quantity": 2.0, "limit_price": 145.0, "time_in_force": "gfd"})
        txt = html.unescape(re.sub(r"<[^>]+>", "", card_text(c, b)))
        r.ok("order_types: the card names the shares and the limit", "Buy  ANET    2 sh limit $145.00" in txt, txt)
        b = sized(c, [{"ticker": "CEG", "sell_all": True, "type": "stop", "stop_price": 270, "good_till": "cancelled"}])
        lg = leg(b, "CEG")
        r.eq("order_types: a stop on all of CEG sells the 1 whole share, GTC",
             (lg["side"], lg["quantity"], lg["type"], lg["stop_price"], lg["time_in_force"], lg["exit"]),
             ("sell", 1.0, "stop_market", 270.0, "gtc", False))
        b = sized(c, [{"ticker": "ANET", "buy_shares": 1, "type": "stop_limit", "stop_price": 155,
                       "limit_price": 157}])
        r.eq("order_types: a stop-limit buy keeps both prices",
             {k: leg(b, "ANET")[k] for k in ("type", "stop_price", "limit_price", "quantity", "dollars")},
             {"type": "stop_limit", "stop_price": 155.0, "limit_price": 157.0, "quantity": 1.0, "dollars": 157.0})
        b = sized(c, [{"ticker": "ANET", "buy_shares": 0.5}])
        r.eq("order_types: a market buy_shares becomes a dollar buy at the quote", leg(b, "ANET")["dollars"], 75.0)
        for label, order, want in (
                ("a limit buy under one share", {"ticker": "ANET", "buy_dollars": 100, "type": "limit",
                                                 "limit_price": 145}, "whole shares"),
                ("a limit with no price", {"ticker": "ANET", "buy_shares": 1, "type": "limit"}, "needs limit_price"),
                ("a stop with a limit price only", {"ticker": "ANET", "buy_shares": 1, "type": "stop",
                                                   "limit_price": 150}, "needs stop_price"),
                ("a market order with a price", {"ticker": "ANET", "buy_dollars": 50, "limit_price": 150},
                 "takes no price"),
                ("a market order till cancelled", {"ticker": "ANET", "buy_dollars": 50, "good_till": "cancelled"},
                 "good for the day only"),
                ("a fractional limit buy", {"ticker": "ANET", "buy_shares": 1.5, "type": "limit",
                                            "limit_price": 145}, "whole shares"),
                ("a limit sale of more than the whole shares", {"ticker": "CEG", "sell_shares": 2, "type": "limit",
                                                                "limit_price": 310}, "whole shares held"),
                ("a limit buy far over the price", {"ticker": "ANET", "buy_shares": 1, "type": "limit",
                                                    "limit_price": 200}, "more than 10% over"),
                ("an unknown type", {"ticker": "ANET", "buy_shares": 1, "type": "trailing"}, "type is market")):
            e = refusal(lambda: sized(c, [order]))
            r.ok(f"order_types: {label} is refused", e is not None and want in e, e)


def case_target_skips():
    """A trade to target says why a name gets no leg."""
    def why(tickers, fraction=1.0, *, positions, exiting=(), prices=None, **kw):
        with case() as c:
            c.snap(positions=positions)
            for t in exiting:
                c.led.set_holding_status(c.gid(), t, "exiting", c.now())
            if prices is not None:
                kw["yf_price_fn"] = prices
            return refusal(lambda: owner_trade(c, tickers, fraction, **kw))

    def skipped(*reasons):
        return ("no order to propose (" + "; ".join(reasons) + "). To own more or less than the plan, give orders "
                "with a dollar size or a new planned share: Python moves the plan to fit")

    held = {"ANET": 2, "CEG": 1, "SGOV": 11}
    r.eq("skips: the cash sleeve", why(["SGOV"], positions=held),
         skipped("SGOV: the cash sleeve is held as cash; it gets no leg"))
    r.eq("skips: an exit with nothing held", why(["ANET"], positions={"CEG": 1, "SGOV": 11}, exiting=["ANET"]),
         skipped("ANET: nothing is held"))
    e = why(["ANET"], positions={"ANET": 0.005, "CEG": 1, "SGOV": 11}, exiting=["ANET"])
    r.ok("skips: an exit under $1", e is not None and "ANET: the exit is too small to send (skip_dust)" in e, e)
    # ANET's gap is $425 - 0.75 x its value: 3.724444 sh leaves +$6, 3.831111 sh leaves -$6.
    r.eq("skips: half of a $6 buy", why(["ANET"], 0.5, positions={**held, "ANET": 3.724444}),
         skipped("ANET: the buy is under $5.00"))
    r.eq("skips: half of a $6 trim", why(["ANET"], 0.5, positions={**held, "ANET": 3.831111}),
         skipped("ANET: the trim is too small to send (skip_below_min)"))
    r.eq("skips: within the minimum of the target", why(["ANET"], positions={**held, "ANET": 3.78}),
         skipped("ANET: it is within $5.00 of its target"))
    r.eq("skips: buys only leaves a name above target", why(["ANET"], positions={**held, "ANET": 5}, only_side="buy"),
         skipped("ANET: it is at or above its target"))
    with case() as c:
        # CEG is in the book, but it is not held and neither the snapshot nor yfinance prices it.
        c.snap(positions={"ANET": 2, "SGOV": 11}, quotes={"ANET": 150.0, "SGOV": 100.0})
        r.eq("skips: a name with no quote refuses the whole trade",
             refusal(lambda: owner_trade(c, ["ANET", "CEG"], yf_price_fn=FakePrices({"ANET": 150.0}))),
             "no quote for CEG; refresh the portfolio first")


def case_styled_target():
    """A limit order sized by a target weight buys when the target is above what is held,
    and sells when it is below."""
    def run(shares, weight):
        with case() as c:
            c.snap(positions={"ANET": shares, "CEG": 1, "SGOV": 11})
            order = {"ticker": "ANET", "target_weight": weight, "type": "limit", "limit_price": 160}
            got = []
            e = refusal(lambda: got.append(sized(c, [order])))
            return e or (got[0]["legs"][0]["side"], got[0]["legs"][0]["quantity"])

    r.eq("styled_target: above what is held -> buy whole shares", run(1, 25), ("buy", 1.0))
    r.eq("styled_target: below what is held -> sell whole shares", run(4, 10), ("sell", 2.0))
    r.eq("styled_target: zero -> sell all", run(4, 0), ("sell", 4.0))
    e = run(2, 15)  # exactly the $300 of $2,000 held: a sale of nothing, not a buy of nothing
    r.ok("styled_target: exactly what is held -> refused as a sale", "sells whole shares" in str(e), e)


def case_unreadable_amounts():
    """A size that is not a number, or is under 0, never sizes an order or moves the plan.

    ANET 4 shares at $150 is $600 of $2,000, the 30% limit per name."""
    kinds = ({}, {"type": "limit", "limit_price": 160}, {"type": "stop", "stop_price": 140},
             {"type": "stop_limit", "stop_price": 155, "limit_price": 160})
    bad = ("abc", "10%", "", "nan", "inf", "-inf", -0.1, -50, True, False, [10], {"pct": 10})
    with case() as c:
        c.snap(positions={"ANET": 4, "CEG": 1, "SGOV": 11})
        made = []
        for key in ("target_weight", "buy_dollars", "buy_shares", "sell_dollars", "sell_shares", "sell_fraction"):
            for value in bad:
                for kind in kinds:
                    order = {"ticker": "ANET", key: value, **kind}
                    e = refusal(lambda: sized(c, [order]))
                    if e is None:
                        made.append((key, value, kind.get("type", "market")))
        r.eq("amounts: no order is built from an unreadable or negative size", made, [])
        over = [k.get("type", "market") for k in kinds
                if refusal(lambda: sized(c, [{"ticker": "ANET", "target_weight": 31, **k}])) is None]
        r.eq("amounts: a target over the limit per name is refused for every order type", over, [])
        c.snap(positions={"ANET": 10, "CEG": 1, "SGOV": 11})       # ANET is over the limit per name
        trim = sized(c, [{"ticker": "ANET", "target_weight": 31, "type": "limit", "limit_price": 160}])
        r.eq("amounts: a limit trim toward the limit may stop above it", trim["legs"][0]["side"], "sell")
        c.snap(positions={"ANET": 4, "CEG": 1, "SGOV": 11})
        priced = []
        for price in ("abc", "nan", "inf", -1, 0, True):
            for kind in ({"type": "limit", "limit_price": price}, {"type": "stop", "stop_price": price},
                         {"type": "stop_limit", "stop_price": 140, "limit_price": price}, {"limit_price": price}):
                if refusal(lambda: sized(c, [{"ticker": "ANET", "sell_shares": 1, **kind}])) is None:
                    priced.append((price, kind.get("type", "market")))
        r.eq("amounts: no order takes a price that is not a number above 0", priced, [])
        whole = [v for v in (True, "all", None, "nan", 0) if refusal(lambda: owner_trade(c, ["ANET"], fraction=v)) is None]
        r.eq("amounts: fraction is 0.25, 0.5 or 1.0, and true is not 1.0", whole, [])
        b = sized(c, [{"ticker": "ANET", "target_weight": "10", "type": "limit", "limit_price": "160"}])
        r.eq("amounts: a number written as text still sizes the order",
             (b["legs"][0]["side"], b["legs"][0]["quantity"]), ("sell", 2.0))


def case_unreadable_weights():
    """A change of the plan takes a weight only as a finite number."""
    with case() as c:
        taken = []
        for value in ("nan", "inf", "abc", "", True, None, [10]):
            for change in ({"kind": "set_weights", "changes": [{"ticker": "ANET", "target_weight": value}]},
                           {"kind": "set_weights", "changes": [{"ticker": "ANET", "target_weight": 20,
                                                                "band": value}]},
                           {"kind": "drop_company", "ticker": "CEG",
                            "redistribute": [{"ticker": "ANET", "target_weight": value}]}):
                if "band" in change.get("changes", [{}])[0] and value is None:
                    continue                                     # no band given
                try:
                    with c.led.connect() as conn:
                        proposals.validate_change(conn, c.cfg, change)
                    taken.append((change["kind"], value))
                except proposals.ProposalError:
                    pass
                except Exception as e:  # noqa: BLE001 — a crash is not a refusal
                    taken.append((change["kind"], value, type(e).__name__))
        r.eq("weights: an unreadable weight or band is refused", taken, [])


def case_unquotable():
    """A name the plan marks quotable: false (the broker cannot price it) is never quoted or traded.
    CEG stands in for spot crypto: held at 0 with a 15% planned share."""
    class NoCEG(FakePrices):
        asked = []

        def __call__(self, t):
            self.asked.append(t)
            return super().__call__(t)

    with case() as c:
        c.snap(positions={"ANET": 2, "SGOV": 11}, quotes={"ANET": 150.0, "SGOV": 100.0})
        with c.led.connect() as conn:
            conn.execute("UPDATE target_portfolio SET quotable=0 WHERE ticker='CEG'")
        px = NoCEG({"ANET": 150.0, "CEG": 300.0, "SPCX": 50.0})
        b = owner_trade(c, ["ANET", "CEG"], yf_price_fn=px)
        r.eq("unquotable: the other name still gets its leg", [l["ticker"] for l in b["legs"]], ["ANET"])
        r.eq("unquotable: the card says why it has none", [s for s in b["skipped"] if s["ticker"] == "CEG"],
             [{"ticker": "CEG", "reason": "the broker cannot quote it (quotable: false)"}])
        e = refusal(lambda: drift_trade(c, ["CEG"], yf_price_fn=px))
        r.ok("unquotable: a drift of it alone makes no card", e is not None and "quotable: false" in e, e)
        for label, orders, fund in (("a buy", [{"ticker": "CEG", "buy_dollars": 50}], None),
                                    ("a limit order", [{"ticker": "CEG", "buy_shares": 1, "type": "limit",
                                                        "limit_price": 300}], None),
                                    ("paying with it", [{"ticker": "ANET", "buy_dollars": 50}], ["CEG"])):
            e = refusal(lambda: sized(c, orders, fund_from=fund, yf_price_fn=px))
            r.ok(f"unquotable: {label} is refused", e is not None and "quotable: false" in e, e)
        proposals.prefetch_prices(c.led, now_dt=c.now_dt() if hasattr(c, "now_dt") else None, yf_price_fn=px)
        r.ok("unquotable: no price is ever asked for it", "CEG" not in px.asked, px.asked)
        tickers = execution.snapshot_prepare(c.led, c.cfg)["tickers"]
        r.ok("unquotable: the snapshot does not ask the broker to quote it", "CEG" not in tickers and "ANET" in tickers,
             tickers)
        ctx = tools.ToolContext(role="desk", runtime=None, secrets=None, led=c.led, cfg=c.cfg, yf_price_fn=px)
        got = {q["ticker"]: q for q in tools.t_get_quotes(ctx, {"tickers": ["ceg", "ANET"]})["quotes"]}
        r.ok("unquotable: the desk gets no quote for it, and is told why",
             got["CEG"]["price"] is None and "quotable: false" in got["CEG"].get("error", "") and "CEG" not in px.asked,
             got["CEG"])
        r.eq("unquotable: the other name in the same call is still quoted", got["ANET"]["price"], 150.0)
        c.snap(positions={"ANET": 2, "CEG": 1, "SGOV": 11}, quotes={"ANET": 150.0, "SGOV": 100.0})
        r.eq("unquotable: a position the broker holds is still quoted",
             tools.t_get_quotes(ctx, {"tickers": ["CEG"]})["quotes"][0]["price"], 300.0)
        c.snap(positions={"SGOV": 11}, quotes={"SGOV": 100.0})
        r.eq("unquotable: a name that is not held is still quoted, in the book or not",
             [q["price"] for q in tools.t_get_quotes(ctx, {"tickers": ["ANET", "SPCX"]})["quotes"]], [150.0, 50.0])
        del px.asked[:]
        c.snap(positions={"ANET": 2, "SGOV": 11}, quotes={"ANET": 150.0, "SGOV": 100.0})
        with c.led.connect() as conn:
            levels.upsert_level(conn, "CEG", "buy_below", 400.0, c.now(), armed=1)
            out = levels.check_levels(conn, now_dt=store.require_ts(c.now()), yf_price_fn=px)
        r.eq("unquotable: no price level fires from another symbol's quote", (out["events"], "CEG" in px.asked),
             ([], False))
        with c.led.connect() as conn:
            rows = proposals.book_rows(conn, proposals.active_goal(conn)["id"])
        r.eq("unquotable: its planned share stays in cash (SGOV 60 + CEG 15)",
             desk_settings.cash_floor_pct({"cash_floor_pct": None}, rows, "SGOV"), 75.0)
        r.eq("unquotable: a set cash floor stays the floor",
             desk_settings.cash_floor_pct({"cash_floor_pct": 5.0}, rows, "SGOV"), 5.0)
        with c.led.connect() as conn:
            conn.execute("UPDATE companies SET status='holding', kind='company' WHERE ticker='CEG'")
            names = news.news_tickers(conn)
            model = brief.build_model(conn, day="2026-10-28", now_dt=store.require_ts(c.now()),
                                      earnings_fn=lambda t: "2026-10-29")
        r.ok("unquotable: no news is fetched for the bare symbol", "CEG" not in names and "ANET" in names, names)
        r.eq("unquotable: the brief takes no earnings date from it", [e["ticker"] for e in model["earnings"]], ["ANET"])
        import tick
        from unittest import mock
        with mock.patch.object(tick, "LEDGER_DB", c.root.db):
            r.ok("unquotable: the price history for the beta is not fetched",
                 "CEG" not in tick._book_tickers() and "ANET" in tick._book_tickers(), tick._book_tickers())


def case_unquotable_every_door():
    """No public quote, SEC company or price level for a quotable: false name, whichever path asks.
    A card that Confirm would refuse is never made."""
    class Rec(FakePrices):
        asked = []

        def __call__(self, t):
            self.asked.append(t)
            return super().__call__(t)

    def identity(conn):
        got = store.get_company(conn, "CEG")
        return got["name"], got["cik"]

    with case() as c:
        c.snap(positions={"ANET": 2, "SGOV": 11}, quotes={"ANET": 150.0, "SGOV": 100.0})
        px = Rec({"ANET": 150.0, "CEG": 300.0})
        with c.led.connect() as conn:
            store.upsert_company(conn, ticker="CEG", kind="company", status="holding", now=c.now(),
                                 name="Constellation", cik="0001868275")
            goal = proposals.active_goal(conn)
            row = next(x for x in proposals.book_rows(conn, goal["id"]) if x["ticker"] == "CEG")
        c.led.upsert_target_holding(goal_id=goal["id"], sleeve=row["sleeve"], ticker="CEG",
                                    target_weight=row["target_weight"], band=row["band"], status="active",
                                    book=row["book"], quotable=False, proxy_ticker=None, updated_at=c.now())
        with c.led.connect() as conn:
            r.eq("door: the mark removes the SEC company the name was given", identity(conn), (None, None))
            store.upsert_company(conn, ticker="CEG", kind="company", status="holding", now=c.now(),
                                 name="Constellation", cik="0001868275")
            r.eq("door: a later write gives it none either", identity(conn), (None, None))
            try:
                edgar.resolve(conn, "ceg")
                why = None
            except edgar.UnknownTicker as e:
                why = str(e)
            r.ok("door: its symbol resolves to no SEC company", why and "quotable: false" in why, why)
            got = quotes.price_for(conn, "CEG", store.require_ts(c.now()), px)
            r.eq("door: no leg or level quote", (got, "CEG" in px.asked), ((None, "unquotable"), False))
        ctx = tools.ToolContext(role="desk", runtime=None, secrets=None, led=c.led, cfg=c.cfg, yf_price_fn=px)
        try:
            ctx.price("CEG")
            why = None
        except tools.ToolError as e:
            why = str(e)
        r.ok("door: no tool price", why and "quotable: false" in why and "CEG" not in px.asked, why)

        with c.led.connect() as conn:
            doc = store.store_document(conn, kind="web", title="t", text="Revenue was 100 this year.",
                                       now=c.now(), ticker="CEG")
            fid = findings.record_finding(conn, ticker="CEG", kind="growth", claim="revenue", quote="Revenue was 100 this year.",
                                          document_id=doc, created_by="analyst", now=c.now())
        sc = {"metric_name": "revenue", "metric_value": 100, "multiple": 2, "finding_id": fid, "finding_ids": [fid]}
        thesis = {"kind": "set_thesis", "ticker": "CEG", "premise_link": "p", "summary": "s",
                  "valuation": {"method": "multiple", "scenarios": {"bear": sc, "base": sc, "bull": sc}}}
        levels_only = {"method": "price_levels", "reason": "r"}
        for label, change in (("on the card", dict(thesis, valuation=levels_only, buy_below=100)),
                              ("in the valuation", dict(thesis, valuation=dict(levels_only, buy_below=100))),
                              ("among the scenarios", dict(thesis, valuation=dict(levels_only,
                                                                                  scenarios={"trim_above": 900})))):
            with c.led.connect() as conn:
                e = refusal(lambda: proposals.build_change(conn, c.cfg, change=change, rationale="x",
                                                           created_by="desk"))
            r.ok(f"door: a price level given {label} is refused when it is proposed",
                 e is not None and "quotable: false" in e, e)
        with c.led.transaction() as conn:
            b = proposals.build_change(conn, c.cfg, change=thesis, rationale="x", created_by="desk")
        r.eq("door: a thesis is proposed with its fair value and no default level",
             (b["change"]["fair_value_base"], b["change"]["buy_below"], b["change"]["trim_above"]),
             (200.0, None, None))
        with c.led.transaction() as conn:
            proposals.apply_change(c.led, conn, c.cfg, proposals.get_proposal(conn, b["proposal_id"]))
        mid = c.owner_msg("set the CEG thesis")
        with c.led.transaction() as conn:
            proposals.apply_owner_change(c.led, conn, c.cfg, change=thesis, rationale="x", owner_message_id=mid,
                                         turn_owner_ids=[mid], role="desk")
        with c.led.connect() as conn:
            r.eq("door: Confirm and the owner's own message store it the same way, with no level",
                 ([x[0] for x in conn.execute("SELECT version FROM theses WHERE ticker='CEG' ORDER BY version")],
                  levels.get_levels(conn, "CEG")), ([1, 2], []))
        try:
            tools.t_price_ladder(ctx, {"ticker": "CEG"})
            why = None
        except tools.ToolError as e:
            why = str(e)
        r.ok("door: the price ladder says it has no price for it",
             why and "quotable: false" in why and "CEG" not in px.asked, why)

        # The downloads themselves: whatever calls them, the gate refuses the symbol.
        import yfinance
        real = (yfinance.Ticker, yfinance.download, yfinance.Search)
        sent = []

        def seen(symbol, *_a, **_k):
            sent.append(symbol)
            raise RuntimeError("the network")

        yfinance.Ticker = yfinance.download = yfinance.Search = seen
        try:
            for label, call in (("technicals", lambda: tools.t_get_technicals(ctx, {"ticker": "CEG"})),
                                ("the last price", lambda: quotes.yf_last_price("ceg")),
                                ("the market cap", lambda: valuation.yf_market_cap("CEG")),
                                ("the earnings date", lambda: valuation.yf_next_earnings("CEG")),
                                ("the news", lambda: fetch_news_items("CEG"))):
                try:
                    call()
                    why = "it answered"
                except Exception as e:  # noqa: BLE001 — what is said is the point
                    why = str(e)
                r.ok(f"door: {label} is not downloaded", "quotable: false" in why and not sent, (why, sent))
            c.snap(positions={"ANET": 2, "SGOV": 11, "CEG": 1}, quotes={"ANET": 150.0, "SGOV": 100.0})
            try:
                quotes.yf_last_price("CEG")
            except RuntimeError:
                pass
            r.eq("door: a symbol the broker holds is its own, and is downloaded", sent, ["CEG"])
            c.snap(positions={"ANET": 2, "SGOV": 11}, quotes={"ANET": 150.0, "SGOV": 100.0})
        finally:
            yfinance.Ticker, yfinance.download, yfinance.Search = real

        with c.led.connect() as conn:
            got = transcripts.fetch_transcript(conn, "CEG", "2026Q2", api_key="k", now=c.now(),
                                               opener=lambda *a, **k: sent.append("transcript"))
            r.eq("door: no transcript is asked for by its symbol", (got["state"], "transcript" in sent), ("error", False))

        # A call on it can never be graded, so none is written and none is fetched.
        with c.led.transaction() as conn:
            try:
                learning.record_forecast(conn, source="proposal", ticker="CEG", p_beat=0.6, stance=1,
                                         made_at=store.require_ts(c.now()), created_by="desk", reason="r",
                                         horizon_days=90)
                why = None
            except learning.ForecastError as e:
                why = str(e)
            r.ok("door: no forecast on it", why and "quotable: false" in why, why)
            conn.execute("INSERT INTO forecasts (source, ticker, benchmark, stance, horizon_days, made_at, "
                         "start_session, due_date, created_by, reason, lesson_ids) VALUES "
                         "('proposal','CEG','SPY',1,90,'2026-01-02T00:00:00Z','2026-01-02','2026-04-02','desk','r','[]')")
            r.eq("door: an earlier forecast on it waits without a download",
                 learning.tickers_due(conn, "2026-12-01").get("CEG"), None)

        # A book marked before the mark removed anything is cleared when it is opened.
        with c.led.connect() as conn:
            conn.execute("UPDATE companies SET name='Constellation', cik='0001868275' WHERE ticker='CEG'")
            conn.execute("INSERT INTO metrics (ticker, as_of, price, metrics_json) VALUES "
                         "('CEG','2026-01-02',31.25,'{}')")
        Ledger(c.led.db_path)
        with c.led.connect() as conn:
            r.eq("door: opening the book removes the identity and the figures",
                 (identity(conn), valuation.latest_metrics(conn, "CEG")), ((None, None), None))


CASES = [case_refuse, case_buy, case_sell, case_entry_max, case_order_scale, case_reserve, case_origin_event,
         case_anti_flip, case_origin_owner, case_supersede, case_expiry, case_card, case_drift, case_quote_source,
         case_verdict_table, case_desk_news, case_owner_quote, case_leg_end, case_requote_copy, case_owner_sized,
         case_owner_sized_requote, case_order_types, case_target_skips,
         case_styled_target, case_unreadable_amounts, case_unreadable_weights,
         case_unquotable, case_unquotable_every_door]

if __name__ == "__main__":
    for fn in CASES:
        try:
            fn()
        except Exception:  # noqa: BLE001 — a crash is one failed case, the others still run
            r.ok(f"{fn.__name__}: runs without an exception", False, traceback.format_exc()[-2500:])
    raise SystemExit(r.done())
