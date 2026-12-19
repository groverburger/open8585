"""Bulk daily OHLCV download with a local parquet cache.

Pattern adapted from ngram_asset_momentum/run_experiment.py, extended to
thousands of symbols: chunked yf.download calls, tidy long format, and a
parquet cache that is reused while fresh.
"""

from __future__ import annotations

import time
from pathlib import Path

import pandas as pd
import yfinance as yf

from .sessions import last_completed_session

CHUNK_SIZE = 200
CACHE_MAX_AGE_HOURS = 20
# Five calendar years gives historical RS calculations a full 252-trading-day
# runway at every date in the retained window.  The published charts need much
# less, but the cache is also our point-in-time price-history store.
LOOKBACK_DAYS = 5 * 366
# Yahoo serves the latest bar for most stocks only hours after the close. Below
# this share of symbols carrying the latest session, the data is not final.
MIN_COVERAGE = 0.9
# A close that moved more than this between two downloads of the same bar means
# Yahoo re-adjusted the history (split or large dividend).
READJUST_TOLERANCE = 0.02


class IncompletePrices(RuntimeError):
    """The latest completed session is missing for too much of the universe."""


def session_coverage(prices: pd.DataFrame, session: pd.Timestamp) -> float:
    """Share of symbols with a bar on `session`."""
    total = prices["symbol"].nunique()
    return prices.loc[prices["date"] == session, "symbol"].nunique() / total if total else 0.0


def readjusted_symbols(old: pd.DataFrame, new: pd.DataFrame) -> set[str]:
    """Symbols whose closes disagree between two downloads of the same bars."""
    both = old[["symbol", "date", "close"]].merge(
        new[["symbol", "date", "close"]], on=["symbol", "date"], suffixes=("_old", "_new"))
    moved = (both["close_new"] / both["close_old"] - 1).abs() > READJUST_TOLERANCE
    return set(both.loc[moved, "symbol"])


def keep_cached_bars(new: pd.DataFrame, cached: pd.DataFrame) -> pd.DataFrame:
    """Add recent cached bars the new download lacks.

    Yahoo can serve a bar at 6 PM and withhold it at 8 PM; a full download must
    not lose it. Re-adjusted symbols are skipped: their cached bars are on the
    old price basis.
    """
    recent = cached[cached["date"] > new["date"].max() - pd.Timedelta(days=10)]
    recent = recent[recent["symbol"].isin(new["symbol"].unique())
                    & ~recent["symbol"].isin(readjusted_symbols(cached, new))]
    return (pd.concat([recent, new], ignore_index=True)
            .drop_duplicates(["symbol", "date"], keep="last")
            .sort_values(["symbol", "date"], ignore_index=True))


def fetch_bars(symbols: list[str], start: str, end: str | None = None) -> pd.DataFrame:
    """Download adjusted daily bars in chunks, long format."""
    frames = []
    total_chunks = (len(symbols) + CHUNK_SIZE - 1) // CHUNK_SIZE
    for i in range(0, len(symbols), CHUNK_SIZE):
        chunk = symbols[i : i + CHUNK_SIZE]
        chunk_no = i // CHUNK_SIZE + 1
        for attempt in range(3):
            try:
                raw = yf.download(
                    tickers=chunk,
                    start=start,
                    end=end,
                    auto_adjust=True,  # adjusted OHLC, raw volume
                    group_by="ticker",
                    threads=True,
                    progress=False,
                )
                break
            except Exception as exc:  # noqa: BLE001 - network layer varies
                wait = 10 * (attempt + 1)
                print(f"  chunk {chunk_no}/{total_chunks} failed ({exc}); retrying in {wait}s")
                time.sleep(wait)
        else:
            print(f"  chunk {chunk_no}/{total_chunks} skipped after retries")
            continue
        tidy = _normalize_chunk(raw, chunk)
        if not tidy.empty:
            frames.append(tidy)
        print(f"  prices chunk {chunk_no}/{total_chunks}: {len(tidy)} rows", flush=True)
    if not frames:
        return pd.DataFrame(columns=["date", "symbol", "open", "high", "low", "close", "volume"])
    prices = pd.concat(frames, ignore_index=True)
    prices["date"] = pd.to_datetime(prices["date"]).dt.tz_localize(None)
    return prices.dropna(subset=["close"]).sort_values(["symbol", "date"], ignore_index=True)


def wait_for_session(prices: pd.DataFrame, session: pd.Timestamp, wait_minutes: float,
                     poll_minutes: float = 15) -> pd.DataFrame:
    """Re-fetch the symbols missing `session` until coverage is adequate.

    Raises IncompletePrices once `wait_minutes` is spent: a screen mixing two
    sessions' closes is worse than a late one.
    """
    deadline = time.time() + wait_minutes * 60
    while True:
        coverage = session_coverage(prices, session)
        print(f"  {coverage:.0%} of symbols have the {session:%Y-%m-%d} bar", flush=True)
        if coverage >= MIN_COVERAGE:
            return prices
        if time.time() + poll_minutes * 60 > deadline:
            raise IncompletePrices(
                f"only {coverage:.0%} of symbols have the {session:%Y-%m-%d} bar (need {MIN_COVERAGE:.0%})")
        time.sleep(poll_minutes * 60)
        have = set(prices.loc[prices["date"] == session, "symbol"])
        missing = sorted(set(prices["symbol"].unique()) - have)
        late = fetch_bars(missing, start=str(session.date()),
                          end=str((session + pd.Timedelta(days=1)).date()))
        prices = (pd.concat([prices, late], ignore_index=True)
                  .drop_duplicates(["symbol", "date"], keep="last")
                  .sort_values(["symbol", "date"], ignore_index=True))


def _normalize_chunk(raw: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """Flatten yfinance's multi-index columns into long format."""
    frames = []
    if raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        for sym in symbols:
            if sym not in raw.columns.get_level_values(0):
                continue
            sub = raw[sym].dropna(how="all")
            if sub.empty:
                continue
            sub = sub.reset_index().rename(columns=str.lower)
            sub["symbol"] = sym
            frames.append(sub)
    else:  # single symbol chunk
        sub = raw.dropna(how="all").reset_index().rename(columns=str.lower)
        sub["symbol"] = symbols[0]
        frames.append(sub)
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out = out.rename(columns={"index": "date"})
    keep = ["date", "symbol", "open", "high", "low", "close", "volume"]
    return out[[c for c in keep if c in out.columns]]


def download_prices(
    symbols: list[str],
    cache_path: Path,
    refresh: bool = False,
    lookback_days: int = LOOKBACK_DAYS,
    wait_minutes: float | None = None,
) -> pd.DataFrame:
    """Daily adjusted OHLCV for `symbols`, long format, cached to parquet.

    With `wait_minutes` set, bars past the last completed session are dropped
    and that session must be nearly complete: waits up to that long for Yahoo
    to publish it, then raises IncompletePrices.
    """
    cache_path = Path(cache_path)
    session = last_completed_session()
    if cache_path.exists() and not refresh:
        age_hours = (time.time() - cache_path.stat().st_mtime) / 3600
        if age_hours <= CACHE_MAX_AGE_HOURS:
            cached = pd.read_parquet(cache_path)
            wanted = cached[cached["symbol"].isin(symbols)]
            fresh = wait_minutes is None or session_coverage(wanted, session) >= MIN_COVERAGE
            if set(symbols) <= set(wanted["symbol"].unique()) and fresh:
                return wanted if wait_minutes is None else wanted[wanted["date"] <= session]

    start = (pd.Timestamp.today() - pd.Timedelta(days=lookback_days)).date()
    prices = fetch_bars(symbols, start=str(start))
    if prices.empty:
        raise IncompletePrices("Yahoo returned no prices; cache was not changed")
    if cache_path.exists():
        prices = keep_cached_bars(prices, pd.read_parquet(cache_path))
    if wait_minutes is not None:
        prices = wait_for_session(prices[prices["date"] <= session], session, wait_minutes)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    prices.to_parquet(cache_path, index=False)
    return prices
