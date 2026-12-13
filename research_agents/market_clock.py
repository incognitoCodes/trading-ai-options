"""market_clock.py — US equity market calendar and advisory run slots.

The advisory runs twice per US trading day: 15 minutes after the 9:30 ET open
(opening noise has settled, quotes are live) and one hour after it (opening
range set, IV has normalised). The scheduler on the trader's machine knows only
local time and nothing about US daylight saving or exchange holidays, so it
fires at every candidate local time and this module decides whether *now* is
one of the real slots.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# (hour, minute, label) in New York time
SLOTS = [
    (9, 45, "open+15m"),
    (10, 30, "open+1h"),
]
SLOT_TOLERANCE_MIN = 12   # scheduler jitter / waking from sleep


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set[date]:
    """Full-day NYSE closures for `year` (standard rules)."""
    hol = set()
    ny = date(year, 1, 1)
    if ny.weekday() != 5:              # a Saturday New Year is not observed
        hol.add(_observed(ny))
    hol.add(_nth_weekday(year, 1, 0, 3))     # Martin Luther King Jr. Day
    hol.add(_nth_weekday(year, 2, 0, 3))     # Washington's Birthday
    hol.add(_easter(year) - timedelta(days=2))  # Good Friday
    hol.add(_last_weekday(year, 5, 0))       # Memorial Day
    if year >= 2022:
        hol.add(_observed(date(year, 6, 19)))  # Juneteenth
    hol.add(_observed(date(year, 7, 4)))     # Independence Day
    hol.add(_nth_weekday(year, 9, 0, 1))     # Labor Day
    hol.add(_nth_weekday(year, 11, 3, 4))    # Thanksgiving
    hol.add(_observed(date(year, 12, 25)))   # Christmas
    return hol


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def current_slot(now: Optional[datetime] = None,
                 tolerance_min: int = SLOT_TOLERANCE_MIN) -> Optional[str]:
    """Label of the run slot `now` falls in, or None (not a slot / market shut)."""
    now = (now or datetime.now(tz=NY)).astimezone(NY)
    if not is_trading_day(now.date()):
        return None
    minutes = now.hour * 60 + now.minute
    for h, m, label in SLOTS:
        if abs(minutes - (h * 60 + m)) <= tolerance_min:
            return label
    return None


def claim_slot(state_dir: Path, slot: str, now: Optional[datetime] = None) -> bool:
    """Record that `slot` ran today; False if it already ran (de-duplicate)."""
    now = (now or datetime.now(tz=NY)).astimezone(NY)
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / f".advisory_ran_{now.date().isoformat()}_{slot}"
    if marker.exists():
        return False
    marker.touch()
    return True
