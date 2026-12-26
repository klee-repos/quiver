#!/usr/bin/env python3
"""Save two market signals next to each desk forecast in HOARD. Run it on the laptop.

The script reads the `forecasts` table of a ledger. It computes `short_z` and `spy_vol20`
from HOARD data that existed before the forecast's start_session. It appends the rows to
`quiver.forecast_signals`. The signals change no trade. The box does not run this script.

    .venv/bin/python hoard_signals.py                 # newest ledger backup
    .venv/bin/python hoard_signals.py --ledger PATH   # a local ledger
    .venv/bin/python hoard_signals.py --dry-run       # print the result, write nothing
"""
import argparse
import datetime as dt
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile

import pandas as pd

PROJECT = "hoard-kvnlee"
TABLE = "quiver.forecast_signals"
COLUMNS = [("forecast_id", "INTEGER"), ("ticker", "STRING"), ("source", "STRING"), ("stance", "INTEGER"),
           ("p_beat", "FLOAT"), ("horizon_days", "INTEGER"), ("made_at", "TIMESTAMP"),
           ("start_session", "DATE"), ("signal_date", "DATE"), ("short_z", "FLOAT"), ("spy_vol20", "FLOAT"),
           ("outcome", "INTEGER"), ("excess", "FLOAT"), ("brier", "FLOAT"), ("resolved_at", "TIMESTAMP"),
           ("fetched_at", "TIMESTAMP")]


def signals(start_session, short_ratio, spy_close):
    """Return (signal_date, short_z, spy_vol20) from the sessions before start_session.

    short_ratio: short volume / total volume by date. spy_close: adjusted close by date.
    The session list is spy_close.index. A value is None when the history is too short.
    """
    days = spy_close.index[spy_close.index < pd.Timestamp(start_session)]
    if not len(days):
        return None, None, None
    ratio = short_ratio.reindex(days)
    short5 = ratio.rolling(5, min_periods=3).mean()
    base = ratio.rolling(60, min_periods=40)
    z = ((short5 - base.mean()) / base.std()).iloc[-1]
    vol = spy_close.reindex(days).pct_change().rolling(20).std().iloc[-1] * 252 ** 0.5
    return (days[-1].date().isoformat(),
            None if pd.isna(z) else round(float(z), 4),
            None if pd.isna(vol) else round(float(vol), 4))


def _run(args, hoard=False, **kw):
    env = dict(os.environ, CLOUDSDK_ACTIVE_CONFIG_NAME="hoard") if hoard else None
    return subprocess.run(args, check=True, capture_output=True, text=True, env=env, **kw).stdout


def _query(sql):
    out = _run(["bq", "query", "--quiet", "--use_legacy_sql=false", f"--project_id={PROJECT}",
                "--format=json", "--max_rows=1000000", sql], hoard=True)
    return pd.DataFrame(json.loads(out or "[]"))


def _newest_backup(folder):
    # The bucket name holds the project id. This repo is public, so read the id from gcloud.
    project = _run(["gcloud", "config", "get-value", "project"]).strip()
    name = sorted(_run(["gcloud", "storage", "ls", f"gs://quiver-state-{project}/ledger/"]).split())[-1]
    packed, path = os.path.join(folder, "ledger.db.gz"), os.path.join(folder, "ledger.db")
    _run(["gcloud", "storage", "cp", name, packed])
    with gzip.open(packed, "rb") as src, open(path, "wb") as out:
        shutil.copyfileobj(src, out)
    return path


def build_rows(ledger_path):
    con = sqlite3.connect(f"file:{ledger_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    found = [dict(r) for r in con.execute(
        "SELECT id AS forecast_id, ticker, source, stance, p_beat, horizon_days, made_at, "
        "start_session, outcome, excess, brier, resolved_at FROM forecasts ORDER BY id")]
    con.close()
    if not found:
        return []
    tickers = sorted({r["ticker"] for r in found})
    if not all(t.replace(".", "").replace("-", "").isalnum() for t in tickers):
        raise ValueError("a ticker holds a character that a query cannot take")
    since = (pd.Timestamp(min(r["start_session"] for r in found)) - pd.Timedelta(days=150)).date()
    names = ",".join(f"'{t}'" for t in tickers)
    short = _query(
        "SELECT symbol, trade_date, SUM(short_volume) / NULLIF(SUM(total_volume), 0) AS ratio "
        f"FROM `{PROJECT}.positioning.finra_short_volume_latest` "
        f"WHERE symbol IN ({names}) AND trade_date >= '{since}' GROUP BY 1, 2")
    spy = _query(
        f"SELECT date, adj_close FROM `{PROJECT}.markets.eod_prices_latest` "
        f"WHERE ticker = 'SPY' AND date >= '{since}' ORDER BY date")
    close = pd.Series(spy.adj_close.astype(float).values, index=pd.to_datetime(spy.date))
    short["trade_date"] = pd.to_datetime(short.trade_date)
    ratios = {t: g.set_index("trade_date").ratio.astype(float) for t, g in short.groupby("symbol")}
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for r in found:
        r["signal_date"], r["short_z"], r["spy_vol20"] = signals(
            r["start_session"], ratios.get(r["ticker"], pd.Series(dtype=float)), close)
        r["fetched_at"] = now
    return found


def save(rows, folder):
    """Append the rows. The view forecast_signals_latest keeps the newest row per forecast."""
    path, schema = os.path.join(folder, "rows.json"), os.path.join(folder, "schema.json")
    with open(path, "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    with open(schema, "w") as f:
        json.dump([{"name": n, "type": t} for n, t in COLUMNS], f)
    if "quiver" not in _run(["bq", "ls", f"--project_id={PROJECT}"], hoard=True).split():
        _run(["bq", "mk", "--dataset", "--location=US", f"{PROJECT}:quiver"], hoard=True)
    _run(["bq", "load", f"--project_id={PROJECT}", "--source_format=NEWLINE_DELIMITED_JSON",
          f"--schema={schema}", TABLE, path], hoard=True)
    view = (f"CREATE OR REPLACE VIEW `{PROJECT}.{TABLE}_latest` AS "
            f"SELECT * FROM `{PROJECT}.{TABLE}` WHERE TRUE "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY forecast_id ORDER BY fetched_at DESC) = 1")
    _run(["bq", "query", "--quiet", "--use_legacy_sql=false", f"--project_id={PROJECT}", view], hoard=True)


def main():
    ap = argparse.ArgumentParser(description="Save forecast signals in HOARD.")
    ap.add_argument("--ledger", help="a local ledger file; the default is the newest backup")
    ap.add_argument("--dry-run", action="store_true", help="write nothing")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as folder:  # holds the backup; removed at the end
        rows = build_rows(args.ledger or _newest_backup(folder))
        if rows and not args.dry_run:
            save(rows, folder)
    print(json.dumps({"ok": True, "forecasts": len(rows), "written": bool(rows) and not args.dry_run,
                      "no_short_z": sum(r["short_z"] is None for r in rows),
                      "no_spy_vol20": sum(r["spy_vol20"] is None for r in rows)}))


if __name__ == "__main__":
    main()
