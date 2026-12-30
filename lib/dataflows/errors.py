"""Typed dataflow errors.

A fetcher must raise ``DataUnavailableError`` rather than return an error string, so a caller
can tell failure from data and fail SAFE (a missing value, never a guessed one).
"""

from __future__ import annotations


class DataUnavailableError(RuntimeError):
    """A core data fetch returned nothing usable (empty or missing)."""
