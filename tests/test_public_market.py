#!/usr/bin/env python3
"""Only ``lib/public_market.py`` downloads by symbol, so the rule for a ``quotable: false`` name
holds for every caller, including one written later."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from desk_fakes import REPO, Results  # noqa: E402

BY_SYMBOL = {"Ticker", "Tickers", "download", "Search", "Lookup"}
GATE = "lib/public_market.py"


def downloads(source: str) -> list:
    """The lines of ``source`` that reach a yfinance call that takes a symbol."""
    tree = ast.parse(source)
    names, found = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.asname or "yfinance" for a in node.names if a.name.split(".")[0] == "yfinance"}
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "yfinance":
            found += [node.lineno for a in node.names if a.name in BY_SYMBOL]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in BY_SYMBOL \
                and isinstance(node.value, ast.Name) and node.value.id in names:
            found.append(node.lineno)
    return sorted(found)


r = Results("public-market")
r.eq("the check sees a renamed import", downloads("import yfinance as x\nx.Ticker('A')\n"), [2])
r.eq("the check sees an imported name", downloads("from yfinance import download\n"), [1])

files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.py"],
                       cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
reach = {f: downloads((REPO / f).read_text()) for f in files
         if not f.startswith(("tests/", "docs/")) and (REPO / f).is_file()}
r.ok("the gate itself is found, so the check works", reach.get(GATE), reach.get(GATE))
r.eq("no other file downloads by symbol", {f: n for f, n in reach.items() if n and f != GATE}, {})
raise SystemExit(r.done())
