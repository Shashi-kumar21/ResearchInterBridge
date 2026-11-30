"""Recommended send times: advice, never a block (Phase 10h, ADR-029).

:func:`recommend` finds the next moment that is:

* Monday to Friday, 09:00 to 17:00 in the recipient's zone (DST-safe: each
  local time is resolved through ``zoneinfo``, so a skipped or repeated hour
  never produces a time outside the window);
* not in December;
* not a public holiday of the recipient's country (the ``holidays`` package,
  loaded lazily per country and year, offline);
* not a configured closure (``RIB_CLOSURES_FILE``, JSON written by the Owner).

It returns the slot and the reasons the earlier times were skipped, so the
student sees why. The student may always send now instead (task.md §3.11 as
amended by ADR-029).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from functools import cache
from pathlib import Path
from typing import Any

START = time(9, 0)
END = time(17, 0)
SEARCH_DAYS = 400


@dataclass(frozen=True, slots=True)
class Closure:
    start: date
    end: date  # inclusive
    label: str
    country: str | None = None
    university: str | None = None


@dataclass(frozen=True, slots=True)
class Slot:
    at: datetime  # UTC-aware
    reasons: tuple[str, ...] = field(default_factory=tuple)


@cache
def _holidays(country_code: str, year: int) -> dict[date, str]:
    try:
        import holidays  # noqa: PLC0415 - loaded lazily per country to keep start-up cheap
    except ImportError:  # pragma: no cover - a declared dependency
        return {}
    try:
        # Always English names: the package otherwise follows the machine's
        # locale, and the advice must read the same everywhere (QA B1 on #68).
        return dict(holidays.country_holidays(country_code, years=year, language="en_US"))
    except (NotImplementedError, KeyError):
        return {}  # a country the package does not cover: nothing invented


def holiday_name(country_code: str | None, day: date) -> str | None:
    if not country_code:
        return None
    return _holidays(country_code, day.year).get(day)


def validate_closures(path: str | Path) -> None:
    """Start-up check for ``RIB_CLOSURES_FILE``; raises ``ValueError`` with the reason."""

    if not Path(path).is_file():
        raise ValueError(f"{path} does not exist")
    closures = load_closures(path)
    for closure in closures:
        if closure.end < closure.start:
            raise ValueError(f"closure {closure.label!r} ends before it starts")


def load_closures(path: str | Path | None) -> tuple[Closure, ...]:
    """Owner-maintained closures, e.g. ``[{"start": "2027-08-01", "end": "2027-08-31",
    "label": "Summer break", "country": "DE"}]``. A missing file means none."""

    if not path or not Path(path).is_file():
        return ()
    entries: list[dict[str, Any]] = json.loads(Path(path).read_text(encoding="utf-8"))
    return tuple(
        Closure(
            start=date.fromisoformat(str(entry["start"])),
            end=date.fromisoformat(str(entry["end"])),
            label=str(entry.get("label") or "Closure"),
            country=entry.get("country"),
            university=entry.get("university"),
        )
        for entry in entries
    )


def _closure(
    day: date, country_code: str | None, university: str | None, closures: tuple[Closure, ...]
) -> str | None:
    for closure in closures:
        if closure.country and closure.country != country_code:
            continue
        if closure.university and closure.university != university:
            continue
        if closure.start <= day <= closure.end:
            return closure.label
    return None


def _blocked(
    day: date,
    country_code: str | None,
    university: str | None,
    closures: tuple[Closure, ...],
    seasonal: bool = True,
) -> str | None:
    if day.weekday() >= 5:
        return "weekend"
    if not seasonal:
        return None
    if day.month == 12:
        return "December (most universities are closed or winding down)"
    name = holiday_name(country_code, day)
    if name:
        return f"public holiday: {name}"
    label = _closure(day, country_code, university, closures)
    if label:
        return f"closure: {label}"
    return None


def _local(day: date, at: time, zone: tzinfo) -> datetime:
    """A wall-clock time made real: round-tripped through UTC so DST gaps resolve."""

    naive = datetime.combine(day, at, tzinfo=zone)
    return naive.astimezone(zone).astimezone(zone)


def recommend(
    now: datetime,
    zone: tzinfo,
    *,
    country_code: str | None = None,
    university: str | None = None,
    closures: tuple[Closure, ...] = (),
    seasonal: bool = True,
) -> Slot:
    """The next recommended moment at or after ``now``, with the reasons for any wait.

    ``seasonal=False`` considers only weekdays and working hours. The worker
    uses it to release a capped send the student chose to send now: their
    choice to ignore December or holiday advice still stands.
    """

    local_now = now.astimezone(zone)
    reasons: list[str] = []
    for offset in range(SEARCH_DAYS):
        day = local_now.date() + timedelta(days=offset)
        blocked = _blocked(day, country_code, university, closures, seasonal)
        if blocked:
            if blocked not in reasons:
                reasons.append(blocked)
            continue
        start, end = _local(day, START, zone), _local(day, END, zone)
        if offset == 0 and local_now >= end:
            reasons.append("after working hours")
            continue
        if offset == 0 and start <= local_now < end:
            return Slot(at=now, reasons=tuple(reasons))
        if offset == 0:
            reasons.append("before working hours")
        return Slot(at=start.astimezone(now.tzinfo or zone), reasons=tuple(reasons))
    return Slot(at=now, reasons=("no suitable day found within a year",))


def advice_now(
    now: datetime,
    zone: tzinfo,
    *,
    country_code: str | None = None,
    university: str | None = None,
    closures: tuple[Closure, ...] = (),
) -> tuple[str, ...]:
    """Why sending right now is not recommended (empty when it is fine)."""

    slot = recommend(now, zone, country_code=country_code, university=university, closures=closures)
    return () if slot.at == now else slot.reasons
