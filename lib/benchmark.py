"""Benchmark window returns for the decision-memory scorecard (PURE).

Given a benchmark's daily closes and the trading calendar, return the fractional move over
one decision's holding window (``outcomes.benchmark_return``, which ``lib.memory.score_return``
turns into alpha), or refuse with a reason. No order path reads it.

THE ANCHOR RULE. No walk-back over a missing observation:

    The anchor for a target date is the LAST TRADING SESSION on or before it, and
    that session MUST be present in the series. Never any other date.

A lag tolerance cannot replace it: only the calendar tells a market holiday from a truncated
series.

PURITY. Stdlib only: no network, config, ledger or clock. The session calendar is INJECTED
by the caller. Returns are FRACTIONS (0.01 == 1%).

Every entry point returns ``(value_or_None, reason)``: a refusal is never an exception and
never a guess. The caller writes NULL, and the row is graded on its absolute return.
"""

from __future__ import annotations

from typing import Dict, Iterable, Optional, Tuple


def _price(raw) -> Optional[float]:
    """A usable close, or None. Rejects non-numerics, NaN, inf and non-positives."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")) or v <= 0:
        return None
    return v


def _day(raw) -> Optional[str]:
    """Normalize to a YYYY-MM-DD key, tolerating a full ISO timestamp."""
    if not raw:
        return None
    s = str(raw).strip()[:10]
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    return s


def session_anchor(series: Dict[str, float], target_date: str,
                   sessions: Iterable[str]) -> Tuple[Optional[str], str]:
    """The date whose close prices ``target_date``, or (None, reason): the last session on
    or before it, which must be present in ``series``. Never search past it."""
    day = _day(target_date)
    if day is None:
        return None, f"unusable target date {target_date!r}"
    if not series:
        return None, "empty benchmark series"

    known = sorted({s for s in (_day(x) for x in sessions) if s is not None})
    if not known:
        return None, "no session calendar supplied"
    # COVERAGE FIRST. If the calendar stops before the target, we can't know that the
    # target was a session, and the rule would silently become a walk-back.
    if day > known[-1]:
        return None, (f"session calendar ends {known[-1]}, before target {day}; "
                      "cannot tell a market closure from a truncated series")
    prior = [s for s in known if s <= day]
    if not prior:
        return None, f"no trading session on or before {day}"
    anchor = max(prior)

    if anchor not in series:
        return None, (f"session {anchor} missing from the benchmark series "
                      f"(incomplete data for {day}; refusing to substitute an earlier close)")
    if _price(series[anchor]) is None:
        return None, f"unusable close for session {anchor}"
    return anchor, ""


def window_return(series: Dict[str, float], start_date: str, end_date: str,
                  sessions: Iterable[str]) -> Tuple[Optional[float], str]:
    """Fractional benchmark move across one decision's holding window.

    ``start_date`` is the decision's trade date and ``end_date`` the date its outcome
    was resolved; each is priced by ``session_anchor``. Close-to-close over the same
    span the position leg covers.
    """
    sessions = list(sessions)
    a, why = session_anchor(series, start_date, sessions)
    if a is None:
        return None, f"start: {why}"
    b, why = session_anchor(series, end_date, sessions)
    if b is None:
        return None, f"end: {why}"
    if b < a:
        return None, f"end session {b} precedes start session {a}"

    p0, p1 = _price(series[a]), _price(series[b])
    if p0 is None or p1 is None:
        return None, "unusable close on an anchor session"
    return (p1 - p0) / p0, ""
