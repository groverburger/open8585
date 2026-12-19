"""Street-EPS refresh policy: which symbols to poll next, and what to record.

Yahoo's earnings-calendar endpoint allows roughly 25 slow calls a minute, so a
weekly run cannot poll everything. Symbols that can reach the list go first;
symbols that keep returning nothing new are retried ever less often.
"""

from __future__ import annotations

import pandas as pd

DAY = 86400
# Days after the last report when the next one is worth looking for.
DUE_AFTER_DAYS = 95
DUE_AFTER_DAYS_HOT = 80
# Past this, a symbol missed two reports: probably no longer covered.
LONG_DEAD_DAYS = 200
# Wait after the 1st, 2nd, ... fruitless attempt (a bit under whole weeks, so
# a run that starts early still counts).
BACKOFF_DAYS = (6, 12, 24, 48, 90)
UNCOVERED_RECHECK_DAYS = 30
# One report is the same event in two downloads if the dates are this close.
SAME_REPORT_DAYS = 20

HOT, NEAR, STALE, UNCHECKED, DEAD = range(5)


def newest(records: list[list] | None) -> str | None:
    return records[-1][0] if records else None


def merge_reported(old: list[list] | None, new: list[list] | None) -> list[list]:
    """Union of two report histories; `new` wins where both cover a report."""
    old, new = old or [], new or []
    dates = [pd.Timestamp(d) for d, _ in new]
    kept = [r for r in old
            if all(abs((pd.Timestamp(r[0]) - d).days) > SAME_REPORT_DAYS for d in dates)]
    return sorted([*kept, *new], key=lambda r: r[0])


def record_attempt(rec: dict, reported: list[list], now: float) -> bool:
    """Fold one poll into `rec`; returns whether it brought a newer report."""
    before = newest(rec.get("reported_eps"))
    rec["reported_eps"] = merge_reported(rec.get("reported_eps"), reported)
    after = newest(rec["reported_eps"])
    advanced = after is not None and (before is None or after > before)
    rec["street_checked_at"] = now
    rec["street_misses"] = 0 if advanced else rec.get("street_misses", 0) + 1
    return advanced


def behind_gaap(rec: dict) -> bool:
    """True when a later GAAP quarter proves the street history is out of date."""
    street, gaap = newest(rec.get("reported_eps")), newest(rec.get("q_eps"))
    return bool(street and gaap and gaap > street)


def tier(rec: dict, now: float, hot: bool, near: bool) -> int | None:
    """Priority tier for one symbol (lower polls first), or None if not due."""
    last = newest(rec.get("reported_eps"))
    age = (pd.Timestamp(now, unit="s") - pd.Timestamp(last)).days if last else None
    if last is None:
        if not (hot or near or rec.get("q_eps")):
            return None
    elif age <= (DUE_AFTER_DAYS_HOT if hot else DUE_AFTER_DAYS) and not behind_gaap(rec):
        return None

    misses = rec.get("street_misses", 0)
    wait = BACKOFF_DAYS[min(misses, len(BACKOFF_DAYS)) - 1] if misses else 0
    if last is None and rec.get("street_checked_at"):
        wait = max(wait, UNCOVERED_RECHECK_DAYS)
    if hot:
        wait = min(wait, BACKOFF_DAYS[0])
    if now - rec.get("street_checked_at", 0) < wait * DAY:
        return None

    if hot:
        return HOT
    if near:
        return NEAR
    if last is None:
        return UNCHECKED
    return DEAD if age > LONG_DEAD_DAYS else STALE


def build_queue(records: dict[str, dict], now: float, hot: set[str], near: set[str]) -> list[tuple[int, str]]:
    """Due symbols as (tier, symbol), least recently polled first within a tier."""
    due = []
    for sym, rec in records.items():
        t = tier(rec, now, sym in hot, sym in near)
        if t is not None:
            due.append((t, rec.get("street_checked_at", 0), sym))
    return [(t, sym) for t, _, sym in sorted(due)]
