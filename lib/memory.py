"""The track record: a compact per-ticker scorecard of the desk's executed decisions.

``exec-commit`` writes one ``decisions`` row per placed leg; ``tick.py reflect`` scores
them into ``outcomes``. ``get_track_record`` reads this scorecard.

Two outcome signals:
- **directional**: did price move the way the call implied. Always computable.
- **actual**: P&L at the POSITION level (from the broker's cost basis), only once traded.

``build_scorecard`` is PURE over already-fetched rows; ``scorecard`` is the ledger-reading
wrapper the desk tool calls.
"""

from __future__ import annotations

from typing import List, Optional

_BULLISH = {"buy", "overweight"}
_BEARISH = {"sell", "underweight"}


def directional_return(decision_price: Optional[float], price_now: Optional[float]) -> Optional[float]:
    """Fractional return from the decision-time price to a later price.

    None when either price is missing or the decision price is non-positive
    (can't form a return) — callers leave the outcome's directional field NULL.
    """
    if not decision_price or decision_price <= 0 or price_now is None:
        return None
    return (price_now - decision_price) / decision_price


def is_hit(signal: Optional[str], ret: Optional[float]) -> Optional[bool]:
    """Was the directional call correct? None for ungradeable calls (Hold/etc.)."""
    if ret is None:
        return None
    s = (signal or "").strip().lower()
    if s in _BULLISH:
        return ret > 0
    if s in _BEARISH:
        return ret < 0
    return None  # Hold / Skip / unknown -> not a directional bet, excluded from hit-rate


def plan_adherence(row: dict, price_now: Optional[float]) -> str:
    """Coarse plan-adherence grade for a resolved decision: did price reach the
    recorded TARGET or breach the recorded STOP since the decision? A desk decision has no
    stop or target, so it grades ``na``; older rows keep their grade.

    Pure over the decision row + a later price. Returns:
      * 'target_hit'    -> price >= the recorded target_price (the plan's upside landed).
      * 'stop_violated' -> price <= the recorded stop_loss (the downside the stop guards fired).
      * 'within'        -> a stop/target was recorded but neither was reached.
      * 'na'            -> no stop/target recorded, or no usable price (not gradeable).
    """
    def _f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    p = _f(price_now)
    if not p or p <= 0:
        return "na"
    stop = _f((row or {}).get("stop_loss"))
    target = _f((row or {}).get("target_price"))
    if target and p >= target:
        return "target_hit"
    if stop and p <= stop:
        return "stop_violated"
    if stop or target:
        return "within"
    return "na"


def _fmt_pct(x: Optional[float]) -> str:
    return f"{x * 100:+.1f}%" if x is not None else "n/a"


def _is_skip(row: dict) -> bool:
    """A decision that put NO capital at risk (Underweight/Sell with no position, or any
    explicit skip). Listed for context but never counted toward skill: grading it poisons
    the hit-rate."""
    return (row.get("intent") or "").strip().lower() == "skip"


def score_return(row: dict) -> Optional[float]:
    """The return the scorecard grades: alpha (excess over the benchmark) when present,
    else the absolute directional return."""
    a = row.get("alpha")
    return a if a is not None else row.get("directional_return")


def build_scorecard(ticker: str, rows: List[dict], recent: int = 6) -> str:
    """Render a compact memory scorecard from decision+outcome rows (newest first).

    PURE: takes already-fetched dicts (as from Ledger.decisions_with_outcomes), returns a
    string (empty when there's no history). Each row may carry directional_return / alpha /
    intent / holding_days / realized_pnl / signal / basis / rationale.

    SKIP decisions are excluded from the graded set; grading and averages use
    ``score_return``.
    """
    if not rows:
        return ""

    positioned = [r for r in rows if not _is_skip(r)]
    resolved = [(r, sr) for r in positioned if (sr := score_return(r)) is not None]
    graded = [(r.get("signal"), sr, is_hit(r.get("signal"), sr)) for (r, sr) in resolved]
    gradeable = [g for g in graded if g[2] is not None]
    n_hit = sum(1 for g in gradeable if g[2])
    scores = [sr for (_r, sr) in resolved]
    avg_dir = (sum(scores) / len(scores)) if scores else None
    # Realized P&L is a NAME-level figure copied onto every pending decision for the ticker
    # when the position closes, so sum only the distinct values.
    realized_vals = {r["realized_pnl"] for r in rows if r.get("realized_pnl") is not None}
    realized_sum = sum(realized_vals) if realized_vals else None
    metric_basis = "excess-vs-benchmark" if any(r.get("alpha") is not None for (r, _sr) in resolved) else "absolute"

    lines = [f"Your prior calls on {ticker}: {len(rows)} decision(s), "
             f"{len(resolved)} resolved on position-taking calls (skips excluded)."]
    if gradeable:
        pct = n_hit / len(gradeable) * 100.0
        tail = f", avg move {_fmt_pct(avg_dir)} ({metric_basis})." if avg_dir is not None else "."
        lines.append(f"Directional hit-rate: {n_hit}/{len(gradeable)} ({pct:.0f}%){tail}")
    elif resolved:
        lines.append(f"Avg move {_fmt_pct(avg_dir)} ({metric_basis}; no directional bets to grade).")
    if realized_sum is not None:
        lines.append(f"Realized P&L on closed positions: ${realized_sum:+.2f}.")

    lines.append("Recent decisions (newest first):")
    for r in rows[:recent]:
        sr = score_return(r)
        outcome = f"{_fmt_pct(sr)} / {r.get('holding_days') or '?'}d" if sr is not None else "pending"
        basis = (r.get("basis") or "").strip()
        basis_tok = f" [{basis}]" if basis else ""
        rationale = (r.get("rationale") or "").strip().replace("\n", " ")
        if len(rationale) > 140:
            rationale = rationale[:140] + "…"
        quote = f' | "{rationale}"' if rationale else ""
        lines.append(f"- {r.get('trade_date')} {r.get('signal')}{basis_tok} -> {outcome}{quote}")
    return "\n".join(lines)


def scorecard(led, ticker: str, limit: int = 8) -> str:
    """Ledger-reading wrapper: fetch recent decisions+outcomes and render them.

    Read-only; never touches the broker or trading limits — this is the decision
    *memory* the analysis path is allowed to see.
    """
    rows = led.decisions_with_outcomes(ticker, limit=limit)
    return build_scorecard(ticker, rows)
