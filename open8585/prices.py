"""Bulk daily OHLCV download with a local parquet cache.

Pattern adapted from ngram_asset_momentum/run_experiment.py, extended to
thousands of symbols: chunked yf.download calls, tidy long format, and a
parquet cache that is reused while fresh.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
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
# Requested symbols Yahoo may have no data for at all before the download is
# considered broken (a failed chunk is 200 symbols, about 4%).
MAX_MISSING_SHARE = 0.02
# An overnight gap at least this large that lasts, on lower share volume, is a
# reverse split Yahoo failed to apply. A real surge trades more shares.
MISSED_SPLIT_GAP = 3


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
    # never reach back before the symbol's own history: those bars would belong
    # to a previous company with the same ticker
    first = recent["symbol"].map(new.groupby("symbol")["date"].min())
    recent = recent[(recent["date"] >= first)
                    & ~recent["symbol"].isin(readjusted_symbols(cached, new))]
    return (pd.concat([recent, new], ignore_index=True)
            .drop_duplicates(["symbol", "date"], keep="last")
            .sort_values(["symbol", "date"], ignore_index=True))


def _impossible(prices: pd.DataFrame) -> pd.Series:
    return (prices["close"] <= 0) | (prices["high"] < prices["low"])


def fetch_bars(symbols: list[str], start: str, end: str | None = None) -> pd.DataFrame:
    """Download daily bars in chunks, long format, adjusted for splits and
    dividends.

    Very large dividends can push Yahoo's adjusted history to zero and below,
    which also ruins the positive bars around it. Symbols showing that are
    re-fetched adjusted for splits only.
    """
    prices = _download(symbols, start, end, auto_adjust=True)
    broken = sorted(prices.loc[_impossible(prices), "symbol"].unique())
    if broken:
        print(f"  corrupt dividend adjustment, using split-only prices: {', '.join(broken)}")
        prices = pd.concat([prices[~prices["symbol"].isin(broken)],
                            _download(broken, start, end, auto_adjust=False)], ignore_index=True)
        prices = prices[~_impossible(prices)]
    return prices.sort_values(["symbol", "date"], ignore_index=True)


def _download(symbols: list[str], start: str, end: str | None, auto_adjust: bool) -> pd.DataFrame:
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
                    auto_adjust=auto_adjust,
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
        # typed, so concatenating it cannot turn real prices into objects
        return pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"), "symbol": pd.Series(dtype=str),
                             **{c: pd.Series(dtype=float) for c in ("open", "high", "low", "close", "volume")}})
    prices = pd.concat(frames, ignore_index=True)
    prices["date"] = pd.to_datetime(prices["date"]).dt.tz_localize(None)
    return prices.dropna(subset=["close"])


def repair_missed_splits(prices: pd.DataFrame) -> pd.DataFrame:
    """Rescale history before reverse splits that Yahoo did not adjust for.

    Left alone, a 1-for-50 split reads as a 50-fold gain and an RS rating of 99.
    """
    prices = prices.sort_values(["symbol", "date"], ignore_index=True)
    # Yahoo sometimes hands back a column of Python objects (seen on a
    # mid-session Monday download), which the arithmetic below cannot use
    cols = ["open", "high", "low", "close", "volume"]
    prices[cols] = prices[cols].apply(pd.to_numeric, errors="coerce").astype(float)
    by = prices.groupby("symbol", sort=False)
    gap = prices["open"] / by["close"].shift(1)
    # cheap test first: only symbols with a large gap need the rolling medians
    suspects = prices["symbol"].isin(prices.loc[gap >= MISSED_SPLIT_GAP, "symbol"].unique())
    if not suspects.any():
        return prices
    part = prices[suspects].copy()
    by = part.groupby("symbol", sort=False)
    before = by["close"].transform(lambda c: c.shift(1).rolling(5, min_periods=1).median())
    after = by["close"].transform(lambda c: c[::-1].rolling(5, min_periods=1).median()[::-1])
    usual_volume = by["volume"].transform(lambda v: v.shift(1).rolling(5, min_periods=1).median())
    split = ((gap[suspects] >= MISSED_SPLIT_GAP) & (after / before >= MISSED_SPLIT_GAP)
             & (part["volume"] < usual_volume))
    if not split.any():
        return prices
    ratio = gap[suspects].round().where(split.fillna(False).astype(bool), 1.0).astype(float)
    # each bar is scaled by every later split of its symbol
    later = ratio[::-1].groupby(part["symbol"][::-1], sort=False).cumprod()[::-1] / ratio
    for col in ("open", "high", "low", "close"):
        part[col] *= later
    part["volume"] = np.round(part["volume"] / later)
    names = sorted(part.loc[split, "symbol"].unique())
    print(f"  repaired {int(split.sum())} unadjusted reverse splits: {', '.join(names[:40])}")
    return pd.concat([prices[~suspects], part]).sort_values(["symbol", "date"], ignore_index=True)


def wait_for_session(prices: pd.DataFrame, session: pd.Timestamp, wait_minutes: float,
                     poll_minutes: float = 15) -> pd.DataFrame:
    """Re-fetch the symbols missing `session` until coverage is adequate.

    Once it is, the stragglers get one last fetch. Raises IncompletePrices once `wait_minutes` is spent: a screen mixing two
    sessions' closes is worse than a late one.
    """
    deadline = time.time() + wait_minutes * 60
    while True:
        coverage = session_coverage(prices, session)
        print(f"  {coverage:.0%} of symbols have the {session:%Y-%m-%d} bar", flush=True)
        enough = coverage >= MIN_COVERAGE
        if coverage == 1:
            return prices
        if not enough and time.time() + poll_minutes * 60 > deadline:
            raise IncompletePrices(
                f"only {coverage:.0%} of symbols have the {session:%Y-%m-%d} bar (need {MIN_COVERAGE:.0%})")
        if not enough:
            time.sleep(poll_minutes * 60)
        have = set(prices.loc[prices["date"] == session, "symbol"])
        missing = sorted(set(prices["symbol"].unique()) - have)
        late = fetch_bars(missing, start=str(session.date()),
                          end=str((session + pd.Timedelta(days=1)).date()))
        prices = (pd.concat([prices, late], ignore_index=True)
                  .drop_duplicates(["symbol", "date"], keep="last")
                  .sort_values(["symbol", "date"], ignore_index=True))
        if enough:
            return prices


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

    With `wait_minutes` set (a publish), always downloads in full, drops bars
    past the last completed session, and requires that session to be nearly
    complete: waits up to that long for Yahoo to publish it, then raises
    IncompletePrices.
    """
    cache_path = Path(cache_path)
    cached = pd.read_parquet(cache_path) if cache_path.exists() else None
    if cached is not None and not refresh and wait_minutes is None:
        age_hours = (time.time() - cache_path.stat().st_mtime) / 3600
        if age_hours <= CACHE_MAX_AGE_HOURS and set(symbols) <= set(cached["symbol"].unique()):
            return cached[cached["symbol"].isin(symbols)]

    start = str((pd.Timestamp.today() - pd.Timedelta(days=lookback_days)).date())
    prices = fetch_bars(symbols, start=start)
    missing = sorted(set(symbols) - set(prices["symbol"].unique()))
    if missing:
        print(f"  retrying {len(missing)} symbols that returned nothing")
        prices = pd.concat([prices, fetch_bars(missing, start=start)], ignore_index=True)
        missing = sorted(set(missing) - set(prices["symbol"].unique()))
    if prices.empty:
        raise IncompletePrices("Yahoo returned no prices; cache was not changed")
    if missing:
        print(f"  no prices for {len(missing)}: {', '.join(missing[:20])}")
        if wait_minutes is not None and len(missing) > MAX_MISSING_SHARE * len(symbols):
            raise IncompletePrices(f"Yahoo returned nothing for {len(missing)} of {len(symbols)} symbols")
    if cached is not None:
        prices = keep_cached_bars(prices, cached)
    if wait_minutes is not None:
        session = last_completed_session()
        prices = wait_for_session(prices[prices["date"] <= session], session, wait_minutes)
    prices = repair_missed_splits(prices)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    prices.to_parquet(cache_path, index=False)
    return prices
