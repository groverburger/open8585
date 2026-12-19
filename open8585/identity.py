"""Company identity across weeks: reused tickers, renamed tickers, returns.

Caches are keyed by ticker, but a ticker is only on loan. A record carries the
name of the company it belongs to, so a new company taking over a dead one's
symbol never inherits its earnings.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd

RETIRED = "retired"
# Words that say nothing about which company it is.
GENERIC = set(
    "the a an of and inc incorporated corp corporation co company ltd limited plc llc lp sa nv ag se ab "
    "holding holdings group trust bancorp international class common stock share shares ordinary "
    "american depositary depository receipts receipt ads adr adrs each representing one new "
    "series beneficial interest units partner partners limited voting non par value".split()
)
_CLASS = re.compile(r"\b(?:class|cl\.?|series) [a-z]\b.*$")
_LISTING = re.compile(r"\b(?:common (?:stock|shares?|units?)|ordinary shares?|american deposit[ao]ry|"
                      r"depositary (?:shares?|receipts?)|shares of beneficial).*$")


def company(name: str) -> str:
    """Listing name reduced to the company: no share class, no punctuation."""
    text = _LISTING.sub("", _CLASS.sub("", str(name).lower()))
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.replace(".", "").replace("'", "")).split())


def same_company(a: str, b: str) -> bool:
    """Lenient: names sharing any distinctive word are one company. A wrong
    "different" only costs a re-download."""
    words = [set(company(x).split()) - GENERIC for x in (a, b)]
    return not all(words) or bool(words[0] & words[1]) or company(a) == company(b)


def renamed_tickers(baseline: pd.DataFrame | None, universe: pd.DataFrame) -> dict[str, str]:
    """{old symbol: new symbol} for companies that changed ticker.

    Only unambiguous cases: exactly one dropped and one added listing with the
    same company name, and no other listing of that company.
    """
    if baseline is None:
        return {}
    before, after = baseline.assign(co=baseline["name"].map(company)), universe.assign(co=universe["name"].map(company))
    gone = before[~before["symbol"].isin(after["symbol"])]
    came = after[~after["symbol"].isin(before["symbol"])]
    single = set(before["co"].value_counts().loc[lambda n: n == 1].index)
    single &= set(after["co"].value_counts().loc[lambda n: n == 1].index)
    pairs = gone.merge(came, on="co", suffixes=("_old", "_new"))
    pairs = pairs[pairs["co"].isin(single) & (pairs["co"] != "")]
    return dict(zip(pairs["symbol_old"], pairs["symbol_new"]))


def sync_records(fund_dir: Path, universe: pd.DataFrame, renames: dict[str, str]) -> dict[str, list[str]]:
    """Make every active fundamentals record belong to the company now using
    its ticker. Displaced records move to fund_dir/retired and come back if
    the same company does. Returns the symbols touched, by action."""
    fund_dir = Path(fund_dir)
    retired = fund_dir / RETIRED
    retired.mkdir(parents=True, exist_ok=True)
    names = dict(zip(universe["symbol"], universe["name"]))
    done: dict[str, list[str]] = {"renamed": [], "retired": [], "reused": [], "restored": []}

    for old, new in renames.items():
        src, dst = fund_dir / f"{old}.json", fund_dir / f"{new}.json"
        if src.exists() and not dst.exists():
            rec = json.loads(src.read_text())
            dst.write_text(json.dumps({**rec, "symbol": new, "company": names[new]}))
            src.unlink()
            done["renamed"].append(f"{old}->{new}")

    for path in sorted(fund_dir.glob("*.json")):
        sym = path.stem
        if sym not in names:
            path.replace(retired / path.name)
            done["retired"].append(sym)
            continue
        rec = json.loads(path.read_text())
        # records from before names were stored belong to the current company
        if not same_company(rec.get("company") or names[sym], names[sym]):
            path.replace(retired / path.name)
            done["reused"].append(sym)
        elif rec.get("company") != names[sym]:
            path.write_text(json.dumps({**rec, "company": names[sym]}))

    for path in sorted(retired.glob("*.json")):
        sym = path.stem
        if sym in names and not (fund_dir / path.name).exists():
            owner = json.loads(path.read_text()).get("company")
            if owner and same_company(owner, names[sym]):
                path.replace(fund_dir / path.name)
                done["restored"].append(sym)
    return done
