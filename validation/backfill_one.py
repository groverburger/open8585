#!/usr/bin/env python3
"""Fetch reported EPS for ONE symbol and update its cache file.
Run as a subprocess so a hung Yahoo call can be hard-killed by the parent
(yfinance can block inside C code where SIGALRM never fires).

Prints "advanced", "unchanged" or "empty" after the symbol.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from open8585.fundamentals import _series_to_records  # noqa: E402
from open8585.street import record_attempt  # noqa: E402


def main() -> None:
    symbol = sys.argv[1]
    data_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "data"
    path = data_dir / "fundamentals" / f"{symbol}.json"
    rec = json.loads(path.read_text()) if path.exists() else {"symbol": symbol}
    ed = yf.Ticker(symbol).get_earnings_dates(limit=12)
    reported = ed["Reported EPS"].dropna() if ed is not None else pd.Series(dtype=float)
    # fruitless polls are recorded too: the queue backs off from them
    advanced = record_attempt(rec, _series_to_records(reported.sort_index()), time.time())
    path.write_text(json.dumps(rec))
    outcome = "advanced" if advanced else "unchanged" if len(reported) else "empty"
    print(f"{symbol}: {outcome} ({len(reported)} quarters)")


if __name__ == "__main__":
    main()
