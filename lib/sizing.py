"""Pure order-sizing clamps for the desk.

No I/O, no broker, no LLM. Every function here is deterministic and unit tested
(``tests/test_units.py``). ``lib/desk/proposals.build_trade`` sizes each leg with these
functions, and ``lib/desk/execution`` re-sizes a leg at the fresh quote. Python sizes
every order; a model never does.

Policy: LONG-ONLY. A sell never exceeds the held quantity, so it never opens a short.
"""

from __future__ import annotations

import math
from typing import Optional, Tuple


def resolve_buy_dollars(gap_dollars, fraction, *, available, min_notional=0.0) -> Tuple[float, str]:
    """min(gap*fraction, available). The caller computes ``available``.
    Below max(min_notional, MIN_SELL_NOTIONAL_USD) -> (0.0, "below_min"). Never negative."""
    try:
        gap = float(gap_dollars or 0.0)
        frac = float(fraction or 0.0)
        avail = float(available or 0.0)
        floor = max(float(min_notional or 0.0), MIN_SELL_NOTIONAL_USD)
    except (TypeError, ValueError):
        return (0.0, "below_min")
    want = gap * frac
    if want <= 0 or avail <= 0:
        return (0.0, "below_min")
    if want <= avail:
        dollars, source = want, "gap"
    else:
        dollars, source = avail, "available"
    dollars = round(dollars, 2)
    if dollars > avail:  # rounding up must never spend more than the caller allows
        dollars = math.floor(avail * 100) / 100.0
    if dollars < floor:
        return (0.0, "below_min")
    return (dollars, source)


def resolve_sell_quantity(held_qty: float, sell_fraction: float) -> float:
    """Shares to sell. Full close -> all held; trim -> a fraction of held.

    Never exceeds the held quantity (long-only; cannot oversell into a short).
    """
    qty = max(0.0, min(held_qty, held_qty * sell_fraction))
    return round(qty, 6)


# Robinhood rejects any fractional order under $1 notional (qty * price); a small trim on a
# thin position can land below it. The sell-side mirror of the buy-side minimum guards.
MIN_SELL_NOTIONAL_USD = 1.0


# Headroom above the broker floor for a bumped-up sell: absorbs a quote move between the
# plan and the fill.
MIN_NOTIONAL_HEADROOM = 1.02


def resolve_sell_quantity_min_notional(
    held_qty: float, raw_qty: float, quote: Optional[float],
    *, min_notional: float = MIN_SELL_NOTIONAL_USD, bump_to_min: bool = True,
) -> Tuple[float, str]:
    """Reconcile a sell's share count against a ``min_notional`` floor, clamped to
    the held quantity.

    ``bump_to_min`` selects what a below-floor sell does: True (default, exits and
    wind-downs) bumps it up to the smallest quantity that clears the floor; False (trims)
    skips it as churn.

    Returns (qty, reason). ``reason`` is one of:
      * "trim"           -> the raw qty already clears the floor; unchanged.
      * "bumped_to_min"  -> bumped up to clear ``min_notional``.
      * "skip_below_min" -> a sub-floor trim, deliberately not sent.
      * "skip_dust"      -> the WHOLE position is under the floor; nothing to sell.
      * "skip_no_quote"  -> no usable quote (never synthesize a price to force a sell).
      * "skip_nothing"   -> nothing held or nothing to trim.

    IMPORTANT: ``skip_dust`` fires BEFORE the bump/skip choice, so a full exit passed a
    raised ``min_notional`` would strand a small position. Keep exits on the $1 Robinhood
    floor (``MIN_SELL_NOTIONAL_USD``) and apply a raised floor to TRIMS only.

    Never exceeds ``held_qty``. A 0 return means SKIP: the caller records a clean
    ``sell_below_min`` skip, not a broker error.
    """
    if held_qty <= 0 or raw_qty <= 0:
        return (0.0, "skip_nothing")
    if not quote or quote <= 0:
        return (0.0, "skip_no_quote")
    raw_qty = min(held_qty, raw_qty)
    if raw_qty * quote >= min_notional:
        return (round(raw_qty, 6), "trim")
    if held_qty * quote < min_notional:
        # The whole position is under the floor: no quantity clears it without
        # overselling. Leave the dust.
        return (0.0, "skip_dust")
    if not bump_to_min:
        # A sub-floor trim is churn: skip it, don't bump it up.
        return (0.0, "skip_below_min")
    # Round UP to the 6 decimals the broker accepts, with headroom above the floor:
    # rounding down puts the order UNDER it. Never exceed the held quantity.
    need = (min_notional * MIN_NOTIONAL_HEADROOM) / quote
    bumped = min(held_qty, math.ceil(need * 1_000_000) / 1_000_000)
    if bumped <= 0:
        return (0.0, "skip_dust")
    return (bumped, "bumped_to_min")


def room_under_target(target_dollars: float, current_mv: float,
                      upper_band_dollars: float = 0.0) -> float:
    """Dollars of headroom before a holding reaches its target weight (+ band):
    max(0, target + band - current). A name at or above target has 0 room."""
    return max(0.0, target_dollars + upper_band_dollars - current_mv)


def resolve_target_sell_quantity(
    held_qty: float, quote: Optional[float], current_mv: float, target_dollars: float,
    *, full_exit: bool = False, upper_band_dollars: float = 0.0,
) -> float:
    """Shares to TRIM down to a target weight (+ band edge), or to FULLY EXIT.

    full_exit sells all held and ignores the band. Otherwise sell only the excess over the
    UPPER BAND EDGE: (current_mv - target_dollars - upper_band_dollars) / quote, clamped to
    held_qty. Stopping at the edge, not the target, avoids buy-then-trim churn. Returns 0
    when within band, the quote is missing, or nothing is held.
    """
    if held_qty <= 0:
        return 0.0
    if full_exit:
        return round(held_qty, 6)
    if not quote or quote <= 0:
        return 0.0
    excess = current_mv - target_dollars - max(0.0, upper_band_dollars)
    if excess <= 0:
        return 0.0
    shares = excess / quote
    return round(max(0.0, min(held_qty, shares)), 6)

