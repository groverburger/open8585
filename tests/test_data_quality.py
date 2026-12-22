"""Universe filters, session completeness and street-EPS polling."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from open8585 import fundamentals, identity, prices, ratings, screen, street, universe
from scripts import publish
from open8585.sessions import is_session, last_completed_session

NOW = pd.Timestamp("2026-12-12 12:00").timestamp()
DAY = 86400


def listing(symbol, name, industry="Computer Software", last_sale=50.0):
    return {"symbol": symbol, "name": name, "industry": industry, "last_sale": last_sale}


def reason(*args, **kwargs):
    return universe.exclusion_reasons(pd.DataFrame([listing(*args, **kwargs)])).iloc[0]


def bars(symbol, closes, end="2026-12-11"):
    dates = [d for d in pd.date_range(end=end, periods=len(closes) * 2 + 10) if is_session(d)][-len(closes):]
    return pd.DataFrame({"date": dates, "symbol": symbol, "open": closes, "high": closes,
                         "low": closes, "close": closes, "volume": 1000})


class UniverseFilters(unittest.TestCase):
    def test_keeps_operating_companies(self):
        for args in [
            ("PFBC", "Preferred Bank Common Stock", "Major Banks"),
            ("MPLX", "MPLX LP Common Units Representing Limited Partner Interests"),
            ("ET", "Energy Transfer LP Common Units"),
            ("KOF", "Coca Cola Femsa S.A.B. de C.V.  American Depositary Shares, each representing 10 Units"),
            ("BSBR", "Banco Santander Brasil SA American Depositary Shares each representing one unit"),
            ("NTRS", "Northern Trust Corporation Common Stock", "Major Banks"),
            ("FBRT", "Franklin BSP Realty Trust Inc. Common Stock", "Real Estate Investment Trusts"),
            ("SBR", "Sabine Royalty Trust Common Stock", "Oil & Gas Production"),
            ("PRE", "Prenetics Global Limited Class A Ordinary Share", "Blank Checks", 9.21),
            ("CNL", "Collective Mining Ltd. Common Shares", "", 10.04),
        ]:
            self.assertEqual(reason(*args), "", args[0])

    def test_drops_everything_else(self):
        for why, *args in [
            ("unit", "OBAWU", "Oxley Bridge Acquisition Limited Unit", "", 10.48),
            ("unit", "BTSGU", "BrightSpring Health Services Inc. Tangible Equity Unit"),
            ("SPAC", "APXT", "Apex Treasury Corporation Class A Ordinary Share", "Blank Checks", 10.2),
            ("SPAC", "PACH", "Pioneer Acquisition I Corp Class A Ordinary Shares", "", 10.45),
            ("SPAC", "GHXI", "Gores Holdings XI Inc. Class A Ordinary Shares", "", 9.92),
            ("fund", "GAB", "Gabelli Equity Trust Inc. (The) Common Stock", "Investment Managers"),
            ("fund", "BTX", "BlackRock Technology and Private Equity Term Trust Common Shares", ""),
            ("debt", "EAI", "Entergy Arkansas LLC First Mortgage Bonds 4.875% Series Due 2066"),
            ("debt", "GJS", "Goldman Sachs Group Securities STRATS Trust", "Finance: Consumer Services"),
            ("warrant/right", "XW", "Example Inc. Warrants"),
            ("preferred", "CHSCN", "CHS Inc Preferred Class B Series 2 Reset Rate"),
            ("fund", "CET", "Central Securities Corporation Common Stock", "Investment Managers"),
            ("fund", "DXYZ", "Destiny Tech100 Inc. Common Stock", ""),
        ]:
            self.assertEqual(reason(*args), why, args[0])

    def test_yahoo_symbols(self):
        for raw, want in [("LEN.B", "LEN-B"), ("BRK/A", "BRK-A"), ("AAIC^B", "AAIC-PB"), ("AAPL", "AAPL")]:
            self.assertEqual(universe.to_yahoo_symbol(raw), want)

    def test_directory_adds_missing_and_drops_flagged(self):
        df = pd.DataFrame([listing("HEI", "Heico", "Aerospace"), listing("SPY", "Some ETF")])
        df["sector"] = "Industrials"
        d = [dict(symbol=s, name=n, etf=e, test=t) for s, n, e, t in [
            ("SPY", "Some ETF", True, False), ("HEI-A", "Heico Corporation Common Stock", False, False),
            ("CFR", "Cullen/Frost Bankers, Inc. Common Stock", False, False),
            ("ZTEST", "Test Common Stock", False, True)]]
        out = universe._add_directory(df, d).fillna("")
        out = universe._fill_industry(out).set_index("symbol")
        self.assertEqual(set(out.index), {"HEI", "HEI-A", "CFR"})
        self.assertEqual(out.loc["HEI-A", "industry"], "Aerospace")
        self.assertEqual(out.loc["CFR", "industry"], "Major Banks")

    def test_old_cache_and_directory_outage(self):
        rows = [{"symbol": "A", "name": "Agilent Common Stock", "industry": "X", "sector": "Y",
                 "marketCap": "1", "lastsale": "$50", "country": "US", "ipoyear": ""}]
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "universe.json"
            cache.write_text(json.dumps(rows))  # format before the directory was added
            self.assertEqual(universe.load_universe(cache)["symbol"].tolist(), ["A"])
            listed = [dict(symbol="CFR", name="Cullen/Frost Common Stock", etf=False, test=False)]
            cache.write_text(json.dumps({"screener": rows, "directory": listed}))
            with mock.patch.object(universe, "_fetch_screener", return_value=rows), \
                 mock.patch.object(universe, "fetch_directory", side_effect=OSError("down")):
                out = universe.load_universe(cache, refresh=True)
            self.assertEqual(set(out["symbol"]), {"A", "CFR"})

    def test_screener_outage_uses_last_copy_and_live_directory(self):
        def row(sym):
            return {"symbol": sym, "name": f"{sym} Common Stock", "industry": "X", "sector": "Y",
                    "marketCap": "1", "lastsale": "$50", "country": "US", "ipoyear": ""}
        listed = [dict(symbol=s, name=f"{s} Common Stock", etf=False, test=False) for s in ("STAYS", "BRK-B", "IPO")]
        down = mock.Mock(side_effect=OSError("Read timed out"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(universe.requests, "get", down), \
             mock.patch.object(universe.time, "sleep"), \
             mock.patch.object(universe, "fetch_directory", return_value=listed):
            cache = Path(tmp) / "universe.json"
            with self.assertRaises(universe.UniverseError):  # nothing to fall back on
                universe.load_universe(cache)
            cache.write_text(json.dumps([row("STAYS"), row("BRK/B"), row("DELISTED")]))
            out = universe.load_universe(cache, refresh=True)
            self.assertEqual(set(out["symbol"]), {"STAYS", "BRK-B", "IPO"})
            # the age of the copy survives the rewrite, so it does expire
            data = json.loads(cache.read_text())
            data["screener_at"] -= 40 * DAY
            cache.write_text(json.dumps(data))
            with self.assertRaises(universe.UniverseError):
                universe.load_universe(cache, refresh=True)

    def test_universe_jump(self):
        base = {f"S{i}" for i in range(5000)}
        self.assertEqual(universe.check_universe(base - {"S1"} | {"NEW"}, base), ({"NEW"}, {"S1"}))
        for bad in [set(list(base)[:4000]), set(list(base)[:4700]), base | {f"N{i}" for i in range(400)}]:
            with self.assertRaises(universe.UniverseError):
                universe.check_universe(bad, base)


class Sessions(unittest.TestCase):
    def test_last_completed_session(self):
        for now, want in [("2026-12-12 11:37", "2026-12-11"), ("2026-11-07 01:47", "2026-11-06"),
                          ("2026-12-11 20:00", "2026-12-10"),  # 3 PM ET, still trading
                          ("2026-11-27 12:00", "2026-11-25"),  # morning after Thanksgiving
                          ("2027-01-01 23:00", "2026-12-31")]:
            self.assertEqual(last_completed_session(pd.Timestamp(now, tz="UTC")), pd.Timestamp(want), now)

    def test_new_year_on_saturday_is_not_observed(self):
        self.assertTrue(is_session(pd.Timestamp("2021-12-31")))


class PriceCompleteness(unittest.TestCase):
    def setUp(self):
        self.session = pd.Timestamp("2026-12-11")

    def test_download_keeps_bars_yahoo_withdrew(self):
        cached = pd.concat([bars("A", [10, 11, 12]), bars("SPLIT", [100, 101, 102])])
        new = pd.concat([bars("A", [10, 11], "2026-12-10"), bars("SPLIT", [50, 50.5], "2026-12-10")])
        out = prices.keep_cached_bars(new, cached)
        self.assertEqual(out[out.symbol == "A"].close.tolist(), [10, 11, 12])
        # the cached SPLIT bar is on the pre-split basis and must not come back
        self.assertEqual(out[out.symbol == "SPLIT"].close.tolist(), [50, 50.5])

    def test_incomplete_session_raises(self):
        mixed = pd.concat([bars("A", [1, 2, 3]), bars("B", [1, 2], "2026-12-10")])
        with self.assertRaises(prices.IncompletePrices):
            prices.wait_for_session(mixed, self.session, wait_minutes=0)

    def test_waits_for_late_bars(self):
        mixed = pd.concat([bars("A", [1, 2, 3]), bars("B", [1, 2], "2026-12-10")])
        with mock.patch.object(prices, "fetch_bars", return_value=bars("B", [3])) as fetch, \
             mock.patch.object(prices.time, "sleep"):
            out = prices.wait_for_session(mixed, self.session, wait_minutes=60)
        self.assertEqual(fetch.call_args.args[0], ["B"])
        self.assertEqual(prices.session_coverage(out, self.session), 1.0)

    def test_readjusted_symbols(self):
        old, new = bars("A", [100, 102]), bars("A", [50, 51])
        self.assertEqual(prices.readjusted_symbols(old, new), {"A"})
        self.assertEqual(prices.readjusted_symbols(old, old), set())


    def test_cached_bars_of_a_previous_company_stay_out(self):
        cached = bars("A", [9, 9, 9], "2026-12-08")
        out = prices.keep_cached_bars(bars("A", [20, 21], "2026-12-11"), cached)
        self.assertEqual(out.close.tolist(), [20, 21])

    def download(self, returned, symbols, **kwargs):
        """download_prices with Yahoo answering only for `returned`."""
        def fetch(wanted, start, end=None):
            got = [bars(s, [1, 2, 3]) for s in wanted if s in returned]
            return pd.concat(got) if got else pd.DataFrame(columns=["date", "symbol", "close"])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(prices, "fetch_bars", side_effect=fetch), \
             mock.patch.object(prices, "last_completed_session", return_value=self.session):
            return prices.download_prices(symbols, Path(tmp) / "p.parquet", **kwargs)

    def test_failed_chunk_stops_a_publish(self):
        symbols = [f"S{i}" for i in range(100)]
        with self.assertRaises(prices.IncompletePrices):
            self.download(symbols[:96], symbols, wait_minutes=0)
        self.assertEqual(self.download(symbols[:99], symbols, wait_minutes=0).symbol.nunique(), 99)
        self.assertEqual(self.download(symbols[:96], symbols).symbol.nunique(), 96)  # local runs go on

    def test_corrupt_adjustment_uses_split_only_prices(self):
        def download(tickers, auto_adjust, **_):
            closes = {"OK": [5, 6, 7], "BAD": [-2, 1, 40] if auto_adjust else [50, 45, 40]}
            return pd.concat({s: bars(s, closes[s]).drop(columns="symbol").set_index("date")
                              for s in tickers}, axis=1)
        with mock.patch.object(prices.yf, "download", side_effect=download):
            out = prices.fetch_bars(["OK", "BAD"], "2026-12-01")
        self.assertEqual(out[out.symbol == "BAD"].close.tolist(), [50, 45, 40])
        self.assertEqual(out[out.symbol == "OK"].close.tolist(), [5, 6, 7])


class MissedSplits(unittest.TestCase):
    def frame(self, closes, volumes):
        out = bars("A", closes)
        out["volume"] = volumes
        return out

    def test_unadjusted_reverse_split_is_rescaled(self):
        quiet = bars("B", [7.0] * 8)
        fixed = prices.repair_missed_splits(pd.concat([
            self.frame([1, 1, 1, 1, 50, 51, 52, 50], [5000] * 4 + [100] * 4), quiet]))
        a = fixed[fixed.symbol == "A"]
        self.assertEqual(a.close.tolist(), [50, 50, 50, 50, 50, 51, 52, 50])
        self.assertEqual(a.volume.tolist(), [100] * 8)
        self.assertEqual(fixed[fixed.symbol == "B"].close.tolist(), [7.0] * 8)
        again = prices.repair_missed_splits(fixed)
        self.assertEqual(again.close.tolist(), fixed.close.tolist())

    def test_split_repair_survives_odd_column_types(self):
        for dtype in ("object", "Int64", "Float64"):
            raw = self.frame([1, 1, 1, 1, 50, 51, 52, 50], [5000] * 4 + [100] * 4)
            raw = raw.astype({c: dtype for c in ("open", "high", "low", "close", "volume")})
            fixed = prices.repair_missed_splits(raw)
            self.assertEqual(fixed.close.tolist(), [50, 50, 50, 50, 50, 51, 52, 50], dtype)

    def test_empty_download_keeps_prices_numeric(self):
        with mock.patch.object(prices.yf, "download", return_value=pd.DataFrame()):
            empty = prices.fetch_bars(["NONE"], "2026-12-01")
        mixed = pd.concat([bars("A", [1.0, 2.0]), empty], ignore_index=True)
        self.assertEqual(mixed["close"].dtype, float)

    def test_two_splits_compound(self):
        fixed = prices.repair_missed_splits(self.frame(
            [1, 1, 1, 10, 10, 10, 50, 50, 50], [5000] * 3 + [500] * 3 + [100] * 3))
        self.assertEqual(fixed.close.tolist(), [50.0] * 9)

    def test_real_moves_are_untouched(self):
        for closes, volumes in [([1, 1, 1, 1, 5, 5, 5, 5], [100] * 4 + [9000] * 4),   # surge
                                ([50, 50, 50, 50, 2, 2, 2, 2], [100] * 4 + [9000] * 4),  # crash
                                ([1, 1, 1, 1, 8, 1, 1, 1], [100] * 4 + [50] * 4)]:  # one bad print
            self.assertEqual(prices.repair_missed_splits(self.frame(closes, volumes)).close.tolist(), closes)


class Identity(unittest.TestCase):
    def table(self, **names):
        return pd.DataFrame({"symbol": list(names), "name": list(names.values())})

    def test_same_company(self):
        for a, b, want in [
            ("Cullen/Frost Bankers, Inc. Common Stock", "Cullen/Frost Bankers Inc. Common Stock", True),
            ("Heico Corporation", "Heico Corporation Class A Common Stock", True),
            ("AH Realty Trust Inc. Common Stock", "AH Realty Trust Common Stock", True),
            ("Organon & Co. Common Stock", "Orion Genomics Inc. Common Stock", False),
            ("Acme Holdings Inc. Common Stock", "Zenith Holdings Inc. Common Stock", False)]:
            self.assertEqual(identity.same_company(a, b), want, (a, b))

    def test_renamed_tickers(self):
        before = self.table(OLD="Acme Inc. Common Stock", X="Xeno Corp Common Stock", GA="Gem Inc. Class A Common Stock")
        after = self.table(NEW="Acme, Inc. Common Stock", Y="Yonder Corp Common Stock",
                           GB="Gem Inc. Class B Common Stock", GC="Gem Inc. Class C Common Stock")
        self.assertEqual(identity.renamed_tickers(before, after), {"OLD": "NEW"})
        self.assertEqual(identity.renamed_tickers(None, after), {})

    def test_sync_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            fund = Path(tmp)
            for sym, co in [("KEEP", "Keep Inc."), ("TAKEN", "Deadco Inc."), ("GONE", "Gone Inc."),
                            ("OLD", "Acme Inc."), ("LEGACY", None)]:
                (fund / f"{sym}.json").write_text(json.dumps({"symbol": sym, "company": co, "v": sym}))
            now = self.table(KEEP="Keep Inc.", TAKEN="Freshly Listed Corp", NEW="Acme Inc.", LEGACY="Legacy Inc.")
            done = identity.sync_records(fund, now, {"OLD": "NEW"})
            self.assertEqual(done, {"renamed": ["OLD->NEW"], "retired": ["GONE"], "reused": ["TAKEN"], "restored": []})
            self.assertEqual({p.stem for p in fund.glob("*.json")}, {"KEEP", "NEW", "LEGACY"})
            self.assertEqual(json.loads((fund / "NEW.json").read_text())["symbol"], "NEW")
            self.assertEqual(json.loads((fund / "LEGACY.json").read_text())["company"], "Legacy Inc.")
            # GONE relists; TAKEN still belongs to the new company
            back = pd.concat([now, self.table(GONE="Gone Inc. Common Stock")])
            self.assertEqual(identity.sync_records(fund, back, {})["restored"], ["GONE"])
            self.assertFalse((fund / "TAKEN.json").exists())


class StreetEps(unittest.TestCase):
    def rec(self, last_days_ago=None, **extra):
        out = {"q_eps": [["2026-03-31", 1.0]], **extra}
        if last_days_ago is not None:
            out["reported_eps"] = [[str(pd.Timestamp(NOW - last_days_ago * DAY, unit="s").date()), 1.0]]
        return out

    def test_queue_order(self):
        records = {"DEAD": self.rec(2000), "STALE": self.rec(128), "NEVER": self.rec(),
                   "HOT": self.rec(), "FRESH": self.rec(30), "NEAR": self.rec(100)}
        queue = [s for _, s in street.build_queue(records, NOW, {"HOT"}, {"NEAR"})]
        self.assertEqual(queue, ["HOT", "NEAR", "STALE", "NEVER", "DEAD"])

    def test_backoff(self):
        def due(days_since, misses, hot=False):
            r = self.rec(400, street_checked_at=NOW - days_since * DAY, street_misses=misses)
            return street.tier(r, NOW, hot, False) is not None
        self.assertTrue(due(7, 1))
        self.assertFalse(due(7, 3))
        self.assertTrue(due(7, 3, hot=True))
        self.assertTrue(due(91, 50))

    def test_gaap_proves_stale(self):
        r = {"reported_eps": [["2026-10-01", 1.0]], "q_eps": [["2026-10-31", 1.0]]}
        self.assertEqual(street.tier(r, NOW, False, False), street.STALE)

    def test_attempt_merges_and_counts(self):
        r = {"reported_eps": [["2010-05-01", 0.1], ["2026-08-06", 1.0]]}
        self.assertFalse(street.record_attempt(r, [], NOW))
        self.assertEqual(r["street_misses"], 1)
        self.assertTrue(street.record_attempt(r, [["2026-08-07", 1.1], ["2026-11-05", 2.0]], NOW))
        self.assertEqual(r["street_misses"], 0)
        self.assertEqual(r["reported_eps"], [["2010-05-01", 0.1], ["2026-08-07", 1.1], ["2026-11-05", 2.0]])

    def test_rating_ignores_how_much_history_is_cached(self):
        # issue #1: 66 cached quarters rated differently from 24
        dates = pd.date_range("2010-05-01", periods=66, freq="91D")
        full = [[str(d.date()), 0.05 * 1.05 ** i] for i, d in enumerate(dates)]
        a = fundamentals.eps_metrics({"symbol": "X", "reported_eps": full})
        b = fundamentals.eps_metrics({"symbol": "X", "reported_eps": full[-24:]})
        self.assertEqual(a, b)

    def test_abandoned_street_coverage_falls_back_to_gaap(self):
        def quarters(end, n, growth):
            days = pd.date_range(end=end, periods=n, freq="91D")
            return [[str(d.date()), growth ** i] for i, d in enumerate(days)]
        rec = {"symbol": "COKE", "reported_eps": quarters("2022-11-02", 12, 1.5), "q_eps": quarters("2026-09-30", 6, 1.1)}
        self.assertEqual(fundamentals.eps_metrics(rec)["eps_source"], "diluted")
        self.assertAlmostEqual(fundamentals.eps_metrics(rec)["eps_q0_growth"], (1.1 ** 4 - 1) * 100)
        # one quarter behind is an ordinary lag, not lost coverage
        rec["reported_eps"] = quarters("2026-08-06", 12, 1.5)
        self.assertEqual(fundamentals.eps_metrics(rec)["eps_source"], "reported")
        # nothing recent at all: no rating today, but still usable for history
        dead = {"symbol": "X", "reported_eps": quarters("2013-11-02", 12, 1.5)}
        self.assertTrue(pd.isna(fundamentals.eps_metrics(dead, pd.Timestamp("2026-12-11"))["eps_q0_growth"]))
        self.assertFalse(pd.isna(fundamentals.eps_metrics(dead)["eps_q0_growth"]))

    def test_failed_refresh_falls_back_to_cached_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = {"symbol": "X", "fetched_at": 0, "q_eps": [["2026-09-30", 1.0]]}
            (Path(tmp) / "X.json").write_text(json.dumps(old))
            with mock.patch.object(fundamentals, "_fetch_one", side_effect=RuntimeError("blocked")):
                self.assertEqual(fundamentals.fetch_fundamentals(["X"], Path(tmp)), {"X": old})

    def test_gaap_refresh_keeps_polling_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "X.json"
            path.write_text(json.dumps({"symbol": "X", "fetched_at": 0, "street_misses": 3,
                                        "street_checked_at": 5.0, "reported_eps": [["2026-08-06", 1.0]]}))
            fetched = {"symbol": "X", "fetched_at": NOW, "reported_eps": [], "q_eps": [["2026-09-30", 2.0]]}
            with mock.patch.object(fundamentals, "_fetch_one", return_value=fetched):
                rec = fundamentals.fetch_fundamentals(["X"], Path(tmp))["X"]
            self.assertEqual((rec["street_misses"], rec["street_checked_at"], rec["fetched_at"]), (3, 5.0, NOW))
            self.assertEqual(rec["reported_eps"], [["2026-08-06", 1.0]])
            self.assertEqual(json.loads(path.read_text()), rec)

    def test_blocked_fetch_is_not_cached_as_fresh(self):
        empty = {"symbol": "X", "fetched_at": NOW, "reported_eps": [], "q_eps": [], "q_revenue": [], "a_eps": []}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(fundamentals.time, "time", return_value=NOW):
            path = Path(tmp) / "X.json"
            path.write_text(json.dumps({"symbol": "X", "fetched_at": 5.0, "q_eps": [["2026-06-30", 1.0]]}))
            with mock.patch.object(fundamentals, "_fetch_one", return_value=dict(empty)):
                rec = fundamentals.fetch_fundamentals(["X"], Path(tmp))["X"]
        self.assertEqual((rec["fetched_at"], rec["q_eps"]), (5.0, [["2026-06-30", 1.0]]))
        with mock.patch.object(fundamentals.time, "time", return_value=NOW + 2 * DAY):
            self.assertFalse(fundamentals._is_fresh(empty, "X"))
            self.assertTrue(fundamentals._is_fresh({**empty, "q_eps": [["2026-09-30", 1.0]]}, "X"))

    def test_refresh_pauses_and_retries_when_throttled(self):
        syms = [f"S{i}" for i in range(10)]
        frame = pd.DataFrame({"symbol": syms, "rs_rating": 90, "price": 50.0, "adv3m": 1e6})
        polled, pauses = [], []

        def child(cmd, **_):
            polled.append(cmd[2])
            ok = bool(pauses)  # Yahoo recovers after the first pause
            return mock.Mock(returncode=0 if ok else 1, stdout=f"{cmd[2]}: advanced" if ok else "",
                             stderr="" if ok else "Traceback\nYFRateLimitError: Too Many Requests")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(publish.subprocess, "run", side_effect=child), \
             mock.patch.object(publish.time, "sleep", side_effect=lambda s: pauses.append(s) if s > 60 else None):
            publish.street_eps_refresh(Path(tmp), 60, frame, frame)
        self.assertEqual(len(pauses), 1)
        self.assertEqual(polled, syms[:8] + syms)


def rated_row(symbol="ORCL", **kw):
    row = {"symbol": symbol, "name": f"{symbol} Corp. Common Stock", "industry": "Software",
           "price": 120.0, "adv3m": 3e7, "adv50": 3e7, "pct_off_high": -51.0, "rs_rating": 35,
           "eps_rating": 76.0, "ad_rating": "C", "sma8": 106.0, "sma50": 118.0}
    return {**row, **kw}


class BearList(unittest.TestCase):
    def test_owens_example_and_each_rule(self):
        cases = {
            "ORCL": {},  # above its 50-day but the 8-day is below: a member, flagged by vs50
            "HIGH": {"pct_off_high": -14.9},
            "RS": {"rs_rating": 85},
            "EPS": {"eps_rating": 85.0},
            "NOEPS": {"eps_rating": float("nan")},
            "AD": {"ad_rating": "B-"},
            "NOAD": {"ad_rating": None},
            "TREND": {"sma8": 119.0},
            "CHEAP": {"price": 14.99},
            "THIN": {"adv3m": 499_999},
            "WEAKER": {"rs_rating": 10, "eps_rating": 20.0, "ad_rating": "E"},
        }
        rated = pd.DataFrame([rated_row(s, **kw) for s, kw in cases.items()])
        bear = screen.bear_screen(rated)
        self.assertEqual(list(bear["symbol"]), ["WEAKER", "ORCL"])
        self.assertAlmostEqual(bear.set_index("symbol").loc["ORCL", "vs_sma50"], (120 / 118 - 1) * 100)
        self.assertEqual(bear.set_index("symbol").loc["ORCL", "eps_rs_sum"], 111)

    def test_one_line_per_company(self):
        rated = pd.DataFrame([rated_row("BELFA", name="Bel Fuse Inc. Class A Common Stock", adv50=1e5),
                              rated_row("BELFB", name="Bel Fuse Inc. Class B Common Stock", adv50=9e5)])
        self.assertEqual(list(screen.bear_screen(rated)["symbol"]), ["BELFB"])

    def test_moving_averages(self):
        closes = [float(c) for c in range(1, 101)]
        m = ratings.compute_price_metrics(bars("X", closes)).iloc[0]
        self.assertEqual((m["sma8"], m["sma50"]), (sum(closes[-8:]) / 8, sum(closes[-50:]) / 50))

    def test_debuts_are_week_over_week(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pd.DataFrame({"symbol": ["A", "OLD"]}).to_csv(d / "bear_2026-12-11.csv", index=False)
            pd.DataFrame({"symbol": ["A", "B"]}).to_csv(d / "bear_2026-12-16.csv", index=False)  # same week
            pd.DataFrame({"symbol": ["Z"]}).to_csv(d / "screen_2026-12-11.csv", index=False)
            got = publish.prior_week_symbols(d, "bear", "2026-12-18", {"OLD": "NEW"})
            self.assertEqual(got, ({"A", "NEW"}, "bear_2026-12-11.csv"))
            self.assertEqual(publish.prior_week_symbols(d, "bear", "2026-12-11", {}), (set(), None))

    def test_fund_suspects(self):
        rated = pd.DataFrame({"symbol": ["FND", "BIO", "MGR", "NEW"],
                              "industry": ["Investment Managers", "Biotech", "Investment Managers", None],
                              "eps_rating": [float("nan"), float("nan"), 60.0, float("nan")]})
        self.assertEqual(publish.fund_suspects(rated), ["FND"])


if __name__ == "__main__":
    unittest.main()
