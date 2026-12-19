"""Universe filters, session completeness and street-EPS polling."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from open8585 import fundamentals, prices, street, universe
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


if __name__ == "__main__":
    unittest.main()
