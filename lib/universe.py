"""Pure book helper: the tradable universe of a book.

No I/O; plain dicts and lists, unit-tested offline. ``tradable_universe`` lists the
names a snapshot must quote (``snapshot-prepare``).
"""

from __future__ import annotations

from typing import List

# The sleeve label marking the cash residual (kept in sync with lib.strategy.CASH_SLEEVE
# without importing it, so this module stays a dependency-free leaf).
_CASH_SLEEVE = "Cash"


def tradable_universe(rows, cash_sleeve_ticker: str = "SGOV") -> List[str]:
    """The engine tickers eligible for analysis from a book's holding rows.

    ``rows`` is an iterable of mappings (ledger ``target_portfolio`` rows or strategy.yaml
    holdings in the same shape), each with ``ticker`` and optional ``sleeve`` / ``quotable``
    / ``status``. Excluded: the cash sleeve (``sleeve == "Cash"`` or
    ``ticker == cash_sleeve_ticker``), non-quotable names, and anything not ``active``.

    Returns uppercased tickers, deduped, original order preserved. An empty result means
    nothing to analyze: no universe, no trades.
    """
    cash = str(cash_sleeve_ticker or "SGOV").strip().upper()
    out: List[str] = []
    seen = set()
    for r in (rows or []):
        ticker = str(r.get("ticker", "") or "").strip().upper()
        if not ticker:
            continue
        sleeve = str(r.get("sleeve", "") or "")
        if ticker == cash or sleeve == _CASH_SLEEVE:
            continue
        if not bool(r.get("quotable", True)):
            continue
        if str(r.get("status", "active")) != "active":
            continue
        if ticker in seen:
            continue
        seen.add(ticker)
        out.append(ticker)
    return out
