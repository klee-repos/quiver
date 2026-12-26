#!/usr/bin/env python3
"""hoard_signals.signals: it reads only the sessions before start_session."""
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hoard_signals import signals  # noqa: E402

days = pd.bdate_range("2026-01-05", periods=80)
close = pd.Series([100 + (i % 3) for i in range(80)], index=days, dtype=float)
ratio = pd.Series([0.40 + 0.01 * (i % 5) for i in range(80)], index=days)

start = days[70]
base = signals(start, ratio, close)
assert base[0] == days[69].date().isoformat() and base[1] is not None and base[2] > 0, base

# A change at or after start_session changes nothing.
later_ratio, later_close = ratio.copy(), close.copy()
later_ratio.iloc[70:], later_close.iloc[70:] = 0.99, 500.0
assert signals(start, later_ratio, later_close) == base

# A short-volume spike before start_session raises short_z.
spike = ratio.copy()
spike.iloc[65:70] = 0.90
assert signals(start, spike, close)[1] > 1 > base[1]

# Short history gives None, not a number. A missing name gives no short_z.
assert signals(days[10], ratio, close)[1:] == (None, None)
assert signals(start, pd.Series(dtype=float), close)[1] is None
assert signals(days[0], ratio, close) == (None, None, None)
print("PASS test_hoard_signals")
