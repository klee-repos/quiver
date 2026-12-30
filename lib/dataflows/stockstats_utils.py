import re
import time
import logging

import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFRateLimitError
import os
from .config import get_config
from .utils import safe_ticker_component

logger = logging.getLogger(__name__)


def yf_retry(func, max_retries=3, base_delay=2.0):
    """Execute a yfinance call with exponential backoff on rate limits.

    yfinance raises YFRateLimitError on HTTP 429 responses but does not
    retry them internally. This wrapper adds retry logic specifically
    for rate limits. Other exceptions propagate immediately.
    """
    for attempt in range(max_retries + 1):
        try:
            return func()
        except YFRateLimitError:
            if attempt < max_retries:
                delay = base_delay * (2 ** attempt)
                logger.warning(f"Yahoo Finance rate limited, retrying in {delay:.0f}s (attempt {attempt + 1}/{max_retries})")
                time.sleep(delay)
            else:
                raise


def _clean_dataframe(data: pd.DataFrame) -> pd.DataFrame:
    """Normalize a stock DataFrame for stockstats: parse dates, drop invalid rows, fill price gaps."""
    data["Date"] = pd.to_datetime(data["Date"], errors="coerce")
    data = data.dropna(subset=["Date"])

    price_cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in data.columns]
    data[price_cols] = data[price_cols].apply(pd.to_numeric, errors="coerce")
    data = data.dropna(subset=["Close"])
    data[price_cols] = data[price_cols].ffill().bfill()

    return data


# Bars each indicator NEEDS before its value means what its name says. stockstats rolls
# with min_periods=1, so a short frame still returns a value under a long-window name. Keep
# a table, not a digit-in-name heuristic: that would leave RSI/MACD/BOLL/ATR unmasked.
# Windows are stockstats' defaults (``stockstats.dft_windows``); the derived columns
# ``macds``/``macdh``/``boll_ub``/``boll_lb`` report none, so they are named here.
_MIN_PERIODS = {
    "close_200_sma": 200, "close_50_sma": 50, "close_10_ema": 10,
    "rsi": 14, "atr": 14,
    "boll": 20, "boll_ub": 20, "boll_lb": 20,
    "macd": 26,                    # longest constituent EMA span
    "macds": 34, "macdh": 34,      # a 9-period EMA *of* the 26-span macd line: 26 + 9 - 1
}

_WINDOW_IN_NAME = re.compile(r"_(\d+)_")


def min_periods_for(indicator: str) -> "int | None":
    """Bars ``indicator`` needs before its value is meaningful, or ``None`` when unknown.

    Table first, then a numeric-suffix fallback for names that carry their window
    (``rsi_14``, ``close_20_sma``). ``None`` means "do not mask": never suppress a value
    on a guess.
    """
    name = str(indicator or "").strip().lower()
    if name in _MIN_PERIODS:
        return _MIN_PERIODS[name]
    m = _WINDOW_IN_NAME.search(f"_{name}_")
    return int(m.group(1)) if m else None


def indicator_at(df, indicator: str, row: int = -1):
    """Value of ``indicator`` at ``row``, or NaN when the frame is SHORTER than the window
    that indicator needs."""
    need = min_periods_for(indicator)
    if need is not None and len(df) < need:
        return float("nan")
    return df[indicator].iloc[row]


def load_ohlcv(symbol: str, curr_date: str) -> pd.DataFrame:
    """Fetch 5 years of OHLCV ending at ``curr_date``, cached, look-ahead filtered.

    The window and the cache filename are anchored to ``curr_date``, NOT to today: a
    today-anchored window gives a dated run too few bars.
    """
    # Reject ticker values that would escape the cache directory when
    # interpolated into the cache filename (e.g. ``../../tmp/x``).
    safe_symbol = safe_ticker_component(symbol)

    if not curr_date:
        # A NaT date would silently return an EMPTY frame (every row fails ``<= NaT``): raise.
        raise ValueError("load_ohlcv requires a curr_date (YYYY-MM-DD)")

    config = get_config()
    curr_date_dt = pd.to_datetime(curr_date)
    if pd.isna(curr_date_dt):
        raise ValueError(f"load_ohlcv got an unparseable curr_date: {curr_date!r}")

    # Window and cache key both anchor to curr_date. yfinance's ``end`` is EXCLUSIVE, so
    # curr_date's own bar needs ``+1 day``; ``min(..., today)`` keeps the live case ending
    # today.
    curr_day = curr_date_dt.normalize()
    today_date = pd.Timestamp.today().normalize()
    start_str = (curr_day - pd.DateOffset(years=5)).strftime("%Y-%m-%d")
    end_str = min(curr_day + pd.Timedelta(days=1), today_date).strftime("%Y-%m-%d")

    os.makedirs(config["data_cache_dir"], exist_ok=True)
    data_file = os.path.join(
        config["data_cache_dir"],
        f"{safe_symbol}-YFin-data-{start_str}-{end_str}.csv",
    )

    if os.path.exists(data_file):
        data = pd.read_csv(data_file, on_bad_lines="skip", encoding="utf-8")
    else:
        data = yf_retry(lambda: yf.download(
            symbol,
            start=start_str,
            end=end_str,
            multi_level_index=False,
            progress=False,
            auto_adjust=True,
        ))
        data = data.reset_index()
        # VALIDATE BEFORE CACHING. yfinance turns any per-ticker failure (timeout, DNS) into
        # an EMPTY frame, not an exception, and yf_retry covers only YFRateLimitError. The
        # cache key is pinned to curr_date, so one cached blip would never heal.
        if data.empty or "Date" not in data.columns:
            from .errors import DataUnavailableError
            raise DataUnavailableError(
                f"Empty OHLCV download for '{symbol}' between {start_str} and {end_str}")
        # Publish atomically so an interrupted write can't leave a truncated CSV behind that
        # every later run would happily read.
        tmp_file = f"{data_file}.{os.getpid()}.tmp"
        data.to_csv(tmp_file, index=False, encoding="utf-8")
        os.replace(tmp_file, data_file)

    data = _clean_dataframe(data)

    # Filter to curr_date to prevent look-ahead bias in backtesting
    data = data[data["Date"] <= curr_date_dt]

    return data


def get_technicals(ticker: str, *, curr_date: "str | None" = None, load=None) -> dict:
    """The ``lib.trend.trend_metrics`` bundle over the full 5-year frame of ``load_ohlcv``.

    ``curr_date`` defaults to today in ET. A shorter frame leaves ``mom_12_1``, ``ret_2y``
    and ``ret_3y`` empty (``momentum_12_1`` needs 253 rows). ``load`` is the test seam for
    ``load_ohlcv``. The return is a JSON-safe dict: the bundle fields plus ``ticker``,
    ``as_of`` and ``last_close``. Technicals are facts. They never create an event.
    """
    from dataclasses import asdict
    from lib import market, trend

    day = curr_date or market.now_et().date().isoformat()
    frame = (load or load_ohlcv)(ticker, day)
    if frame is None or len(frame) == 0 or "Close" not in frame.columns:
        from .errors import DataUnavailableError
        raise DataUnavailableError(f"no OHLCV rows for '{ticker}' at {day}")
    close = [float(x) for x in frame["Close"].tolist()]
    high = [float(x) for x in frame["High"].tolist()] if "High" in frame.columns else None
    low = [float(x) for x in frame["Low"].tolist()] if "Low" in frame.columns else None
    bundle = trend.trend_metrics(close, high=high, low=low)
    out = asdict(bundle)
    last = frame["Date"].iloc[-1] if "Date" in frame.columns else None
    out["ticker"] = str(ticker).upper()
    out["as_of"] = pd.Timestamp(last).strftime("%Y-%m-%d") if last is not None else day
    out["last_close"] = close[-1] if close else None
    return out
