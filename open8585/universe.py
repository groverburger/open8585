"""US common-stock universe with industry classification.

Uses NASDAQ's free screener API, which returns every NYSE/NASDAQ/AMEX
listed stock with name, last price, market cap, sector, and industry in a
single request, cross-checked against NASDAQ Trader's official symbol directory
(ETF/test flags, and exchanges the screener skips). The industry field (~150 groups) stands in for IBD's 197
proprietary industry groups.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pandas as pd
import requests

SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

# NASDAQ Trader's symbol directory: the official listing files, with ETF and
# test-issue flags. Covers exchanges the screener misses (a listing that moves
# to NYSE Texas silently vanishes from the screener).
DIRECTORY_URLS = (
    "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt",
)

# Non-common listings, by name. Checked in order; the first hit is the reason
# reported by exclusion_reasons(). Matched against the lowercased name.
NAME_RULES = (
    ("warrant/right", r"\bwarrants?\b|\brights?\b(?! management)"),
    # "Common Units" are MLP equity (MPLX, ET) and an ADS may represent units
    # (KOF, BSBR); every other unit is a SPAC or tangible-equity bundle
    ("unit", r"^(?!.*(?:common units?|depositary)).*(?:\bunits?\s*$|\bunits?, each|\bequity units?\b)"),
    ("preferred", r"\bpreferred (?:stock|shares?|securit|units?|series|class)|\bpreference shares?"
                  r"|\bpreferred\s*$|%.*\bpreferred\b|\bpreferred\b.*%"),
    ("debt", r"\bnotes\b|\bdebentures?\b|% (?:senior|junior)|mortgage bonds|\bstrats\b"
             r"|synthetic fixed-income|structured products corp|\bcorts\b|lehman abs"),
    ("SPAC", r"\bacquisitions? (?:[ivx]+ |\d+ )?(?:corp|co\b|company|inc|ltd|limited|group|holdings)"
             r"|acquisition ?\d* corp|\bacquisition [ivx\d]+\b|\bacquisition(?:s)? (?:class|ordinary)"
             r"|\bmerger corp|blank check|\bspac\b"),
    ("fund", r"\bfundo?\b|barings corporate investors|fs credit opportunities"),
)
# These mark a trust/beneficial-interest listing as a closed-end fund when it
# is not real estate or a royalty trust.
FUND_INDUSTRIES = {
    "Finance Companies", "Finance/Investors Services", "Investment Managers",
    "Investment Bankers/Brokers/Service", "Trusts Except Educational Religious and Charitable",
}
FUND_SPONSORS = (
    r"blackrock|eaton vance|invesco|gabelli|gamco|franklin|john hancock|western asset|"
    r"guggenheim|nuveen|bny mellon|abrdn|royce|thornburg|calamos|pimco|putnam|eagle point|mfs "
)
FUND_WORDS = r"\btrust\b|beneficial interest|municipal|term trust|income portfolio"
NOT_A_FUND = r"realty|real estate|mortgage|property|properties|royalty|royality|reit\b|lodging|bancorp"

# NASDAQ keeps some companies in its "Blank Checks" bucket after they complete
# a merger. Real operating companies go here; everything else there is a shell.
BLANK_CHECK_KEEP = {"PRE", "TMS", "OXSQ"}  # Prenetics, Teamshares, Oxford Square
# Closed-end funds whose listing reads like an ordinary company ("Central
# Securities Corporation Common Stock") under an ordinary industry, so no name
# rule can tell. Found by hand; publish.py prints new suspects each week.
KNOWN_FUNDS = {
    "CET",   # Central Securities
    "CSQ",   # Calamos Strategic Total Return
    "DXYZ",  # Destiny Tech100
    "EQS",   # Equus Total Return
    "ETO",   # Eaton Vance Tax-Advantaged Global Dividend Opportunities
    "GAM",   # General American Investors
    "GLU",   # Gabelli Global Utility & Income
    "MPV",   # Barings Participation Investors
    "OXLC",  # Oxford Lane Capital
    "PDCC",  # Pearl Diver Credit
    "PSUS",  # Pershing Square USA
    "PWRL",  # Powerlaw
    "SOR",   # Source Capital
    "SPMC",  # Sound Point Meridian Capital
    "TY",    # Tri-Continental
    "TYG",   # Tortoise Energy Infrastructure
}

CACHE_MAX_AGE_DAYS = 3
# When the screener is down, its last good copy stands in for this long, with
# delistings and new issues taken from the symbol directory.
SCREENER_FALLBACK_DAYS = 28

# NASDAQ's screener leaves `industry` blank for a handful of listings
# (spinoffs and recent movers). Patches below apply ONLY when the source
# field is empty, assigning the bucket their closest peers carry.
INDUSTRY_OVERRIDES = {
    "GEV": ("Industrials", "Industrial Machinery/Components"),   # GE Vernova - turbines/grid, peers VRT/POWL/NVT
    "BELFA": ("Industrials", "Electrical Products"),             # Bel Fuse - electronic components, peer APH
    "BELFB": ("Industrials", "Electrical Products"),
    "ELVA": ("Industrials", "Industrial Machinery/Components"),  # Electrovaya - lithium battery systems
    # NYSE Texas listings, absent from the screener and so without an industry
    "CFR": ("Finance", "Major Banks"),
    "IBOC": ("Finance", "Major Banks"),
    "OBK": ("Finance", "Major Banks"),
    "DDS": ("Consumer Discretionary", "Department/Specialty Retail Stores"),
    "CECO": ("Industrials", "Industrial Machinery/Components"),
    # multi-class names the screener leaves blank
    "BRK-A": ("Finance", "Property-Casualty Insurers"),
    "BRK-B": ("Finance", "Property-Casualty Insurers"),
    "BF-A": ("Consumer Staples", "Beverages (Production/Distribution)"),
    "BF-B": ("Consumer Staples", "Beverages (Production/Distribution)"),
    "MOG-A": ("Industrials", "Industrial Machinery/Components"),
    "MOG-B": ("Industrials", "Industrial Machinery/Components"),
}

# Sanity limits on the weekly universe (see check_universe).
MIN_UNIVERSE = 4500
MAX_DROPPED_SHARE = 0.03
MAX_ADDED_SHARE = 0.05


class UniverseError(RuntimeError):
    """The directory returned something that does not look like the market."""


def _fetch_screener(attempts: int = 3) -> list[dict]:
    for attempt in range(attempts):
        try:
            resp = requests.get(
                SCREENER_URL,
                params={"tableonly": "true", "limit": "25000", "download": "true"},
                headers=HEADERS,
                timeout=60,
            )
            resp.raise_for_status()
            rows = resp.json()["data"]["rows"]
            if len(rows) < MIN_UNIVERSE:
                raise ValueError(f"only {len(rows)} rows")
            return rows
        except Exception as exc:  # noqa: BLE001 - outages take many forms
            if attempt == attempts - 1:
                raise UniverseError(f"NASDAQ screener unavailable: {exc}") from exc
            time.sleep(20 * (attempt + 1))
    raise AssertionError("unreachable")


def _parse_number(text: str | None) -> float:
    if not text:
        return float("nan")
    try:
        return float(str(text).replace("$", "").replace(",", "").replace("%", ""))
    except ValueError:
        return float("nan")


def to_yahoo_symbol(symbol: str) -> str:
    """NASDAQ uses BRK/A and AAIC^B style symbols; Yahoo uses BRK-A / AAIC-PB."""
    symbol = symbol.strip()
    if "^" in symbol:
        base, _, series = symbol.partition("^")
        return f"{base}-P{series}" if series else base
    return symbol.replace("/", "-").replace(".", "-")


def fetch_directory() -> list[dict]:
    """Official listings as [{symbol, name, etf, test}], symbols in Yahoo format."""
    out = []
    for url in DIRECTORY_URLS:
        resp = requests.get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=60)
        resp.raise_for_status()
        lines = resp.text.splitlines()
        header = lines[0].split("|")
        if "Security Name" not in header or not lines[-1].startswith("File Creation Time"):
            raise ValueError(f"unexpected or truncated directory file: {url}")
        for line in lines[1:-1]:
            row = dict(zip(header, line.split("|")))
            raw = row.get("ACT Symbol") or row.get("Symbol") or ""
            if not raw or "$" in raw:  # $ marks preferred series
                continue
            # "Acme Inc. - Common Stock" -> the screener's "Acme Inc. Common Stock"
            name = re.sub(r"\s+-\s+", " ", row["Security Name"]).strip()
            out.append({"symbol": to_yahoo_symbol(raw), "name": name,
                        "etf": row.get("ETF") == "Y", "test": row.get("Test Issue") == "Y"})
    return out


def exclusion_reasons(df: pd.DataFrame) -> pd.Series:
    """Why each listing is not an operating company's common stock ("" = keep).

    Needs columns symbol, name, industry, last_sale.
    """
    name = df["name"].str.lower()
    industry = df["industry"].fillna("")
    reason = pd.Series("", index=df.index, dtype=object)

    def mark(mask: pd.Series, why: str) -> None:
        reason[mask & (reason == "")] = why

    mark(df["symbol"].str.contains("^", regex=False), "preferred")
    for why, pattern in NAME_RULES:
        mark(name.str.contains(pattern, regex=True), why)
    mark((industry == "Blank Checks") & ~df["symbol"].isin(BLANK_CHECK_KEEP), "SPAC")
    # New shells arrive with no industry and names that say nothing ("Gores
    # Holdings XI"). They are ordinary shares pinned near the $10 trust value.
    # A real new issue caught here returns once NASDAQ assigns its industry.
    mark((industry == "") & df["last_sale"].between(9.5, 11.5)
         & name.str.contains(r"ordinary shares?\b", regex=True)
         & ~name.str.contains("depositary"), "SPAC")
    fundlike = name.str.contains(FUND_WORDS, regex=True) & ~name.str.contains(NOT_A_FUND, regex=True)
    sponsored = name.str.contains(FUND_SPONSORS, regex=True)
    mark(fundlike & (industry.isin(FUND_INDUSTRIES) | sponsored), "fund")
    mark(industry == "Trusts Except Educational Religious and Charitable", "fund")
    mark(df["symbol"].isin(KNOWN_FUNDS), "fund")
    return reason


def _add_directory(df: pd.DataFrame, directory: list[dict]) -> pd.DataFrame:
    """Drop listings the directory flags as ETFs or test issues, and add common
    stock the screener does not carry."""
    listed = pd.DataFrame(directory).drop_duplicates("symbol")
    flagged = set(listed.loc[listed["etf"] | listed["test"], "symbol"])
    df = df[~df["symbol"].isin(flagged)]
    extra = listed[~listed["symbol"].isin(flagged | set(df["symbol"]))]
    common = extra["name"].str.contains(
        r"common stock|common shares?|common units|ordinary shares?|class [a-c]\b|american depositary",
        case=False, regex=True)
    extra = extra.loc[common, ["symbol", "name"]]
    return pd.concat([df, extra], ignore_index=True)


def _fill_industry(df: pd.DataFrame) -> pd.DataFrame:
    """Patch blank industries: hand overrides, then a sibling share class."""
    for sym, (sector, industry) in INDUSTRY_OVERRIDES.items():
        hit = (df["symbol"] == sym) & (df["industry"] == "")
        df.loc[hit, ["sector", "industry"]] = [sector, industry]
    base = df["symbol"].str.replace(r"-[A-Z]$", "", regex=True)
    known = df[df["industry"] != ""].assign(base=base).drop_duplicates("base").set_index("base")
    blank = (df["industry"] == "") & base.isin(known.index) & (base.duplicated(keep=False))
    for col in ("sector", "industry"):
        df.loc[blank, col] = base[blank].map(known[col])
    return df


def check_universe(symbols: set[str], baseline: set[str] | None) -> tuple[set[str], set[str]]:
    """Compare with last week's universe; returns (added, dropped).

    Raises UniverseError when the list is implausibly small or moved by more
    than normal weekly churn (a truncated or reformatted directory response).
    """
    if len(symbols) < MIN_UNIVERSE:
        raise UniverseError(f"only {len(symbols)} stocks in the universe (floor {MIN_UNIVERSE})")
    if not baseline:
        return set(), set()
    added, dropped = symbols - baseline, baseline - symbols
    if len(dropped) > MAX_DROPPED_SHARE * len(baseline) or len(added) > MAX_ADDED_SHARE * len(baseline):
        raise UniverseError(f"universe moved too much in one week: {len(added)} added, "
                            f"{len(dropped)} dropped of {len(baseline)}")
    return added, dropped


def _read_cache(cache_path: Path) -> dict:
    """{screener, directory, screener_at}; older caches hold only screener rows."""
    if not cache_path.exists():
        return {"screener": [], "directory": [], "screener_at": 0}
    data = json.loads(cache_path.read_text())
    if isinstance(data, list):
        data = {"screener": data, "directory": []}
    return {"screener_at": cache_path.stat().st_mtime, **data}


def load_universe(cache_path: Path, refresh: bool = False, allow_stale: bool = False) -> pd.DataFrame:
    """Return the listed-stock universe as a DataFrame.

    Columns: symbol (Yahoo format), name, sector, industry, market_cap,
    country, ipo_year. Cached as JSON; refetched when older than
    CACHE_MAX_AGE_DAYS or on refresh=True.
    """
    cache_path = Path(cache_path)
    stale = True
    if cache_path.exists() and not refresh:
        age_days = (time.time() - cache_path.stat().st_mtime) / 86400
        stale = age_days > CACHE_MAX_AGE_DAYS
    if (stale and not allow_stale) or refresh:
        cached = _read_cache(cache_path)
        directory_is_live = True
        try:
            directory = fetch_directory()
        except Exception as exc:  # noqa: BLE001 - optional second source
            # keep last week's copy: losing it would drop every stock only it carries
            print(f"  ::warning::symbol directory unavailable ({exc}); using the cached copy if any")
            directory, directory_is_live = cached["directory"], False
        try:
            rows, screener_at = _fetch_screener(), time.time()
        except UniverseError as exc:
            rows, screener_at = cached["screener"], cached["screener_at"]
            age_days = (time.time() - screener_at) / 86400
            if not rows or not directory_is_live or age_days > SCREENER_FALLBACK_DAYS:
                raise
            print(f"::warning::{exc}; using the copy from {age_days:.0f} days ago with today's directory")
            listed = {d["symbol"] for d in directory}
            rows = [r for r in rows if "^" in r["symbol"] or to_yahoo_symbol(r["symbol"]) in listed]
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(
            {"screener": rows, "directory": directory, "screener_at": screener_at}))
    else:
        cached = _read_cache(cache_path)
        rows, directory = cached["screener"], cached["directory"]

    df = pd.DataFrame(rows)
    df = df.rename(columns={"marketCap": "market_cap", "ipoyear": "ipo_year"})
    df["symbol"] = df["symbol"].astype(str).str.strip()
    df["name"] = df["name"].astype(str).str.strip()
    df["industry"] = df["industry"].astype(str).str.strip()
    df["sector"] = df["sector"].astype(str).str.strip()
    df["market_cap"] = df["market_cap"].map(_parse_number)
    df["last_sale"] = df["lastsale"].map(_parse_number)

    df = df[~df["symbol"].str.contains("^", regex=False)].copy()  # preferred series
    df["symbol"] = df["symbol"].map(to_yahoo_symbol)
    if directory:
        df = _add_directory(df, directory)
    df[["sector", "industry"]] = df[["sector", "industry"]].fillna("")
    df = df.drop_duplicates(subset="symbol").reset_index(drop=True)
    df = _fill_industry(df)
    reasons = exclusion_reasons(df)
    counts = reasons[reasons != ""].value_counts()
    print("  excluded: " + (", ".join(f"{n} {why}" for why, n in counts.items()) or "nothing"))
    df = df[reasons == ""]
    keep = ["symbol", "name", "sector", "industry", "market_cap", "last_sale", "country", "ipo_year"]
    return df[keep].reset_index(drop=True)
