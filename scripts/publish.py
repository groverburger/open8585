#!/usr/bin/env python3
"""Weekly publish pipeline: run the screen, render charts, and build the
static site artifacts for the GitHub Pages `site` branch.

Outputs:
  site/       index.html, ratings.html, breadth.html, charts/*.png, fonts/, data/*.csv
  archive/    one screen CSV per run (committed to master; also the
              dataset for the debut backtest and week-over-week diffs),
              plus the daily A/D breadth CSV/PNG

Usage:
  python3 scripts/publish.py                       # full run
  python3 scripts/publish.py --skip-backfill --max-charts 5   # quick test
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from open8585 import charts, street  # noqa: E402
from open8585.identity import renamed_tickers, sync_records  # noqa: E402
from open8585.prices import IncompletePrices  # noqa: E402
from open8585.ratings import MIN_HISTORY_DAYS  # noqa: E402
from open8585.screen import ScreenConfig, bear_screen, run_screen  # noqa: E402
from open8585.universe import FUND_INDUSTRIES, UniverseError, check_universe, load_universe  # noqa: E402


# This many failed or (for symbols known to have coverage) empty answers in a
# row mean Yahoo is throttling: pause, then retry the same symbols.
THROTTLE_STREAK = 8
THROTTLE_PAUSE_SECONDS = 300


def street_eps_refresh(data_dir: Path, budget_minutes: float, rated: pd.DataFrame,
                       survivors: pd.DataFrame) -> None:
    """Refresh street EPS from Yahoo before rating, via killable subprocesses
    (the endpoint rate-limits under load and can hang; see
    validation/backfill_one.py). open8585/street.py decides the order."""
    fund = data_dir / "fundamentals"
    fund.mkdir(parents=True, exist_ok=True)
    records = {}
    for sym in rated["symbol"]:
        path = fund / f"{sym}.json"
        records[sym] = json.loads(path.read_text()) if path.exists() else {"symbol": sym}
    hot = set(survivors["symbol"])
    near = set(rated.loc[(rated["rs_rating"] >= 75) & (rated["price"] >= 12)
                         & (rated["adv3m"] >= 300_000), "symbol"])
    queue = street.build_queue(records, time.time(), hot, near)
    tiers = [t for t, _ in queue]
    print(f"[street] due: {tiers.count(street.HOT)} list candidates, {tiers.count(street.NEAR)} near, "
          f"{tiers.count(street.STALE)} stale, {tiers.count(street.UNCHECKED)} uncovered, "
          f"{tiers.count(street.DEAD)} long dead; budget {budget_minutes:.0f} min")
    deadline = time.time() + budget_minutes * 60
    total, advanced, done = len(queue), 0, 0
    failed: list[tuple[int, str]] = []  # the current streak
    pending = deque(queue)
    while pending and time.time() < deadline:
        t, sym = item = pending.popleft()
        outcome, error = "", ""
        try:
            run = subprocess.run(
                [sys.executable, str(ROOT / "validation" / "backfill_one.py"), sym, str(data_dir.resolve())],
                capture_output=True, text=True, timeout=25, cwd=ROOT,
            )
            outcome = run.stdout
            if run.returncode:
                error = (run.stderr.strip().splitlines() or ["no output"])[-1]
        except subprocess.TimeoutExpired:
            # the child died before recording the attempt
            error = "timed out"
            street.record_attempt(records[sym], [], time.time())
            (fund / f"{sym}.json").write_text(json.dumps(records[sym]))
        covered = bool(records[sym].get("reported_eps")) and t != street.DEAD
        if error or (covered and ": empty" in outcome):
            failed.append(item)
            if len(failed) >= THROTTLE_STREAK:
                print(f"::warning::street EPS: {len(failed)} failures in a row, last: {error or 'empty answer'}")
                if time.time() + THROTTLE_PAUSE_SECONDS > deadline:
                    break
                time.sleep(THROTTLE_PAUSE_SECONDS)
                pending.extendleft(reversed(failed))
                failed = []
        else:
            done += 1
            advanced += ": advanced" in outcome
            if ": empty" not in outcome:  # an uncovered symbol's silence proves nothing
                failed = []
        time.sleep(1.2)
    print(f"[street] answered {done}/{total}, {advanced} got a newer quarter")


def load_baseline(path: Path) -> pd.DataFrame | None:
    """Last published universe (symbol, name, industry), if there is one."""
    return pd.read_csv(path, keep_default_na=False) if path.exists() else None


def report_universe(universe: pd.DataFrame, baseline: pd.DataFrame | None, allow_jump: bool) -> None:
    """Print weekly adds and drops; abort when they are implausible."""
    symbols = set(universe["symbol"])
    before = set(baseline["symbol"]) if baseline is not None else None
    try:
        check_universe(symbols, before)
    except UniverseError as exc:
        if not allow_jump:
            sys.exit(f"ABORT: {exc}. If the change is real, rerun with --allow-universe-jump.")
        print(f"::warning::{exc} (allowed)")
    lines = [f"Universe: {len(symbols)} stocks"]
    if baseline is not None:
        for label, table, syms in (("added", universe, symbols - before), ("dropped", baseline, before - symbols)):
            names = table[table["symbol"].isin(syms)].sort_values("symbol")
            lines.append(f"{len(names)} {label}: "
                         + "; ".join(f"{s} ({n[:40]})" for s, n in zip(names["symbol"], names["name"])))
    for line in lines:
        print(f"[universe] {line}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as fh:
            fh.write("\n\n".join(lines) + "\n")


def prior_week_symbols(archive_dir: Path, prefix: str, run_date: str,
                       renames: dict[str, str]) -> tuple[set[str], str | None]:
    """Symbols on the newest `prefix`_<date>.csv from an earlier ISO week, and
    its file name.

    Debuts are WEEK-over-week: "first appearance on the weekly list" is the
    methodology's signal, so mid-week or same-week reruns never eat a debut.
    A company that only changed ticker is neither a debut nor a drop-off.
    """
    this_week = pd.Timestamp(run_date).isocalendar()[:2]
    prior = sorted(
        p for p in archive_dir.glob(f"{prefix}_*.csv")
        if pd.Timestamp(p.stem.split("_")[1]).isocalendar()[:2] < this_week
    )
    if not prior:
        return set(), None
    symbols = pd.read_csv(prior[-1], keep_default_na=False)["symbol"]
    return {renames.get(s, s) for s in symbols}, prior[-1].name


def fund_suspects(rated: pd.DataFrame) -> list[str]:
    """Listings that may be closed-end funds the universe filters missed: a
    finance industry and no earnings data at all. (Funds report no EPS, which
    keeps them off both lists; they still count in the RS percentiles.)"""
    hit = rated["industry"].isin(FUND_INDUSTRIES) & rated["eps_rating"].isna()
    return sorted(rated.loc[hit, "symbol"])


def eps_ttm_series(symbol: str, data_dir: Path) -> pd.Series | None:
    """Trailing-twelve-month EPS by report date, from cached fundamentals."""
    p = data_dir / "fundamentals" / f"{symbol}.json"
    if not p.exists():
        return None
    rec = json.loads(p.read_text())
    records = rec.get("reported_eps") or rec.get("q_eps") or []
    if len(records) < 4:
        return None
    dates = [pd.Timestamp(d) for d, _ in records]
    vals = [v for _, v in records]
    ttm = [sum(vals[i - 3: i + 1]) for i in range(3, len(vals))]
    return pd.Series(ttm, index=dates[3:])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--site-dir", type=Path, default=ROOT / "site")
    ap.add_argument("--archive-dir", type=Path, default=ROOT / "archive")
    ap.add_argument("--backfill-minutes", type=float, default=40)
    ap.add_argument("--price-wait-minutes", type=float, default=100,
                    help="how long to wait for Yahoo to publish the latest session")
    ap.add_argument("--allow-universe-jump", action="store_true",
                    help="publish even when the stock universe changed implausibly")
    ap.add_argument("--skip-backfill", action="store_true")
    ap.add_argument("--max-charts", type=int, default=None, help="cap charts (testing)")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--allow-degraded", action="store_true",
                    help="publish even when most EPS ratings fell back to GAAP")
    args = ap.parse_args()

    try:
        universe = load_universe(args.data_dir / "universe.json", refresh=args.refresh)
    except UniverseError as exc:
        sys.exit(f"ABORT: {exc}. Nothing was published; rerun later.")
    baseline_path = args.archive_dir / "universe.csv"
    baseline = load_baseline(baseline_path)
    report_universe(universe, baseline, args.allow_universe_jump)
    renames = renamed_tickers(baseline, universe)
    for action, syms in sync_records(args.data_dir / "fundamentals", universe, renames).items():
        if syms:
            print(f"[identity] {len(syms)} {action}: {', '.join(syms[:30])}")

    def refresh_street(rated: pd.DataFrame, survivors: pd.DataFrame) -> None:
        # before rating, so quarters reported this week are in this week's ratings
        if not args.skip_backfill:
            street_eps_refresh(args.data_dir, args.backfill_minutes, rated, survivors)

    cfg = ScreenConfig(data_dir=args.data_dir, refresh=args.refresh,
                       price_wait_minutes=args.price_wait_minutes)
    try:
        screen, rated = run_screen(cfg, before_fundamentals=refresh_street)
    except IncompletePrices as exc:
        sys.exit(f"ABORT: {exc}. Nothing was published; rerun later.")
    # The daily breadth job rates whatever is in the price cache, so leave only
    # what was rated here plus new issues still building history.
    prices_path = args.data_dir / "prices.parquet"
    prices = pd.read_parquet(prices_path)
    young = prices.groupby("symbol").size().loc[lambda n: n < MIN_HISTORY_DAYS].index
    prices = prices[prices["symbol"].isin(set(rated["symbol"]) | set(young))]
    prices.to_parquet(prices_path, index=False)
    # lists are dated by the session they were computed from, not by the clock
    run_date = prices["date"].max().date().isoformat()

    # Data-quality gate: the EPS ratings were calibrated on street
    # (reported) EPS. If most of the list rated from the GAAP fallback,
    # the street-EPS pipeline is degraded (a missing lxml once made every
    # earnings-calendar call silently return empty in CI, churning half
    # the list) and publishing would reflect data damage, not the market.
    street_share = (screen["eps_source"] == "reported").mean() if len(screen) else 0.0
    print(f"[quality] street-EPS share of list: {street_share:.0%}")
    if street_share < 0.5 and not args.allow_degraded:
        sys.exit("ABORT: street-EPS share below 50% (expected ~85%) - the "
                 "fundamentals cache is degraded - check dependencies (lxml), "
                 "the data store, and rate limits, or pass --allow-degraded.")

    behind = [s for s in screen["symbol"]
              if street.behind_gaap(json.loads((args.data_dir / "fundamentals" / f"{s}.json").read_text()))]
    print(f"[quality] {len(behind)} of {len(screen)} rated on out-of-date street EPS: {', '.join(behind)}")
    if len(behind) > 0.1 * len(screen):
        print("::warning::over 10% of the list is rated without its latest reported quarter")

    args.archive_dir.mkdir(parents=True, exist_ok=True)
    prev_symbols, prev_name = prior_week_symbols(args.archive_dir, "screen", run_date, renames)
    debuts = set(screen["symbol"]) - prev_symbols if prev_symbols else set()
    dropoffs = prev_symbols - set(screen["symbol"])
    screen.to_csv(args.archive_dir / f"screen_{run_date}.csv", index=False)
    universe.sort_values("symbol")[["symbol", "name", "industry"]].to_csv(baseline_path, index=False)
    print(f"[diff] {len(debuts)} debuts, {len(dropoffs)} drop-offs vs "
          f"{prev_name or '(no prior-week baseline yet)'}")

    bear = bear_screen(rated, cfg)
    prev_bear, prev_bear_name = prior_week_symbols(args.archive_dir, "bear", run_date, renames)
    bear_debuts = set(bear["symbol"]) - prev_bear if prev_bear else set()
    bear.to_csv(args.archive_dir / f"bear_{run_date}.csv", index=False)
    print(f"[bear] {len(bear)} stocks, {len(bear_debuts)} debuts vs "
          f"{prev_bear_name or '(no prior-week baseline yet)'}")

    suspects = fund_suspects(rated)
    print(f"[universe] {len(suspects)} finance listings with no earnings data "
          f"(funds the filters missed?): {', '.join(suspects[:60])}")

    print("[charts] rendering")
    spx = charts.get_benchmark(args.data_dir / "benchmark.parquet", through=prices["date"].max())
    chart_dir = args.site_dir / "charts"
    # both lists link to charts
    listed = pd.concat([screen, bear[~bear["symbol"].isin(screen["symbol"])]], ignore_index=True)
    # every list member must ship with a chart: --max-charts caps fresh
    # renders for testing, but members whose PNG is missing render anyway
    members = listed if args.max_charts is None else listed.head(args.max_charts)
    want = set(members["symbol"])
    want |= {s for s in listed["symbol"] if not (chart_dir / f"{s}.png").exists()}
    rendered = 0
    for _, row in listed[listed["symbol"].isin(want)].iterrows():
        daily = (prices[prices["symbol"] == row["symbol"]]
                 .set_index("date").sort_index())
        charts.render_chart(row["symbol"], str(row.get("name", "")), daily, spx,
                            chart_dir / f"{row['symbol']}.png",
                            eps_ttm=eps_ttm_series(row["symbol"], args.data_dir))
        rendered += 1
    # prune charts for symbols no longer on the list
    current = set(listed["symbol"])
    pruned = 0
    for png in chart_dir.glob("*.png"):
        if png.stem not in current:
            png.unlink()
            pruned += 1
    still_missing = [s for s in current if not (chart_dir / f"{s}.png").exists()]
    print(f"[charts] rendered {rendered}, pruned {pruned} orphans, "
          f"missing after build: {len(still_missing)}")
    if still_missing:
        sys.exit(f"ABORT: members without charts: {still_missing}")

    from open8585.site import build_pages_site  # noqa: E402
    run_stamp = pd.Timestamp.now(tz="America/Los_Angeles").strftime("%Y-%m-%d %H:%M %Z")
    build_pages_site(screen, rated, debuts, dropoffs, run_date, args.site_dir,
                     assets_dir=ROOT / "assets" / "fonts", run_stamp=run_stamp,
                     bear=bear, bear_debuts=bear_debuts)
    from open8585 import breadth  # noqa: E402
    from open8585.site import build_breadth_page  # noqa: E402
    history, added, _ = breadth.update(prices, args.archive_dir / "ad_breadth.csv")
    build_breadth_page(args.archive_dir / "ad_breadth.csv", args.site_dir)
    print(f"[breadth] {added} new session(s) through {history['date'].max():%Y-%m-%d}")
    print(f"[done] {len(screen)} stocks, {len(bear)} on the bear list · site/ ready")


if __name__ == "__main__":
    main()
    # An abandoned Yahoo call can hang its thread forever, and a normal exit
    # would wait for it.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
