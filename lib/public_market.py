"""Every download of public market data by a symbol goes through here.

A name the plan marks ``quotable: false`` (spot crypto) has a symbol that names another security
on the public market. So nothing is downloaded for it by that symbol, unless the broker holds it.
The rule used to be checked by each caller, and each review found a caller without it.
``tests/test_public_market.py`` fails when any other file downloads by symbol.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path


class Unquotable(ValueError):
    """A public download was asked for a symbol that names something else there."""


_book: str | None = None


def use_book(db_path) -> None:
    """The ledger whose plan says which names have no public symbol. Opening a ledger calls it."""
    global _book
    _book = str(db_path)


def _blocked() -> set:
    from lib.desk import store
    path = Path(_book or os.environ.get("QUIVER_LEDGER_DB")
                or Path(__file__).resolve().parents[1] / "state" / "ledger.db")
    if not path.exists():      # no ledger, so no plan that marks a name
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        try:
            return store.unpriced_tickers(conn)
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):
                return set()
            raise


def check(symbol):
    """``symbol`` back, or ``Unquotable``. ``BRK-B`` on Yahoo is ``BRK.B`` in the plan."""
    s = str(symbol).strip().upper()
    if {s, s.replace("-", ".")} & _blocked():
        raise Unquotable(f"{s}: the broker cannot quote it (quotable: false), and that symbol "
                         f"names something else on the public market")
    return symbol


def ticker(symbol):
    import yfinance as yf
    return yf.Ticker(check(symbol))


def download(symbol, **kwargs):
    import yfinance as yf
    return yf.download(check(symbol), **kwargs)


def search(symbol, **kwargs):
    import yfinance as yf
    return yf.Search(check(symbol), **kwargs)
