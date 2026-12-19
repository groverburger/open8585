#!/usr/bin/env python3
"""Append missing Yahoo daily bars to the existing price parquet cache."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from open8585.prices import LOOKBACK_DAYS, fetch_bars, readjusted_symbols, repair_missed_splits


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, default=ROOT/"data"/"prices.parquet")
    parser.add_argument("--through", type=pd.Timestamp, required=True,
                        help="Inclusive final session requested")
    parser.add_argument("--overlap-days", type=int, default=0,
                        help="also re-fetch this many calendar days before the cached end, "
                             "replacing those bars (fills bars a too-early run missed)")
    args = parser.parse_args()

    existing = pd.read_parquet(args.cache)
    existing["date"] = pd.to_datetime(existing.date).dt.tz_localize(None)
    last_date = existing.date.max()
    if last_date >= args.through and not args.overlap_days:
        print(f"cache already reaches {last_date.date()}")
        return

    symbols = sorted(existing.symbol.unique())
    start = (min(last_date, args.through)-pd.Timedelta(days=args.overlap_days)
             +pd.Timedelta(days=1)).date().isoformat()
    end = (args.through+pd.Timedelta(days=1)).date().isoformat()
    new = fetch_bars(symbols, start, end)
    if new.empty:
        raise RuntimeError("Yahoo returned no new price rows; cache was not changed")

    # A split or large dividend re-bases the whole history; appending new bars
    # to old ones would look like a crash. Reload those symbols in full.
    rebased = sorted(readjusted_symbols(existing, new))
    if rebased:
        print(f"re-adjusted by Yahoo, reloading in full: {', '.join(rebased)}")
        history_start = (args.through - pd.Timedelta(days=LOOKBACK_DAYS)).date().isoformat()
        full = fetch_bars(rebased, history_start, end)
        existing = existing[~existing.symbol.isin(full.symbol.unique())]
        new = pd.concat([new[~new.symbol.isin(full.symbol.unique())], full], ignore_index=True)
    combined = pd.concat([existing, new], ignore_index=True)
    combined = (
        combined.dropna(subset=["close"])
        .drop_duplicates(["symbol", "date"], keep="last")
        .sort_values(["symbol", "date"])
    )
    combined = repair_missed_splits(combined)
    temporary = args.cache.with_suffix(".incremental.tmp.parquet")
    combined.to_parquet(temporary, index=False)
    temporary.replace(args.cache)
    print(f"added {len(new):,} rows through {new.date.max().date()}")
    print(f"symbols on final fetched session: {new.loc[new.date.eq(new.date.max()), 'symbol'].nunique():,}")


if __name__ == "__main__":
    main()
