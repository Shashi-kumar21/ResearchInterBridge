"""Recipient timezones (Phase 10h, ADR-029).

* **Country default.** A country whose IANA zones all keep the same UTC offset
  through the year (Germany, India, Japan, ...) gets that zone automatically.
  The tables come from the bundled ``tzdata`` files (``zone.tab``,
  ``iso3166.tab``), offline.
* **Student confirmation.** For a multi-zone country (US, Canada, Australia,
  Brazil, Spain, ...) the student picks the zone once per university. It is
  stored per user (:func:`confirm`), exported, and deleted with the account.
* **Never guessed.** Without either, :func:`zone_for` returns ``None``. The
  app then offers no recommended time (``Send now`` still works) and never
  schedules automatically.
"""

from __future__ import annotations

import importlib.resources
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import db
from .errors import SendError

#: Common spellings that differ from ``iso3166.tab`` names.
ALIASES = {
    "usa": "US",
    "united states of america": "US",
    "u.s.": "US",
    "us": "US",
    "uk": "GB",
    "united kingdom": "GB",
    "great britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "south korea": "KR",
    "korea": "KR",
    "republic of korea": "KR",
    "north korea": "KP",
    "czechia": "CZ",
    "the netherlands": "NL",
    "holland": "NL",
    "russian federation": "RU",
    "taiwan": "TW",
    "hong kong": "HK",
    "vietnam": "VN",
    "uae": "AE",
    "united arab emirates": "AE",
    "iran": "IR",
    "turkey": "TR",
    "türkiye": "TR",
}


#: Countries with one official civil time although ``zone.tab`` lists more.
OFFICIAL = {"CN": "Asia/Shanghai"}
#: Multi-zone countries where almost every university uses the capital's zone:
#: pre-selected in the picker, still confirmed by the student (QA n1 on #68).
SUGGESTED = {"ES": "Europe/Madrid", "PT": "Europe/Lisbon", "CL": "America/Santiago"}


def suggested_zone(code: str | None) -> str | None:
    return SUGGESTED.get(code or "")


@dataclass(frozen=True, slots=True)
class ZoneChoice:
    """How a recipient's zone was decided, and the options for confirming it."""

    zone: str | None
    source: str | None  # 'confirmed', 'country' or None
    country_code: str | None
    options: tuple[str, ...]


def _read(name: str) -> str:
    return (importlib.resources.files("tzdata.zoneinfo") / name).read_text(encoding="utf-8")


@cache
def _countries() -> dict[str, str]:
    names: dict[str, str] = {}
    for line in _read("iso3166.tab").splitlines():
        if line and not line.startswith("#"):
            code, name = line.split("\t", 1)
            names[name.strip().casefold()] = code
            names[name.split("(")[0].strip().casefold()] = code
    return names


@cache
def _zones() -> dict[str, tuple[str, ...]]:
    found: dict[str, list[str]] = {}
    for line in _read("zone.tab").splitlines():
        if line and not line.startswith("#"):
            code, _, zone = line.split("\t")[:3]
            found.setdefault(code, []).append(zone)
    return {code: tuple(zones) for code, zones in found.items()}


def country_code(country: str | None) -> str | None:
    """An ISO 3166 code for a country name or code, or ``None`` if unknown."""

    if not country or not country.strip():
        return None
    text = country.strip()
    if len(text) == 2 and text.upper() in _zones():
        return text.upper()
    key = text.casefold()
    return ALIASES.get(key) or _countries().get(key)


@cache
def zones_of(code: str) -> tuple[str, ...]:
    return _zones().get(code, ())


@cache
def single_zone(code: str) -> str | None:
    """The zone if every zone of the country keeps the same offsets all year."""

    if code in OFFICIAL:
        return OFFICIAL[code]
    zones = zones_of(code)
    if not zones:
        return None
    probes = [datetime(2026, month, 15, 12, tzinfo=UTC) for month in range(1, 13)]
    offsets = {
        tuple(probe.astimezone(ZoneInfo(zone)).utcoffset() for probe in probes) for zone in zones
    }
    return zones[0] if len(offsets) == 1 else None


def choice(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    university_key: str | None,
    country: str | None,
) -> ZoneChoice:
    code = country_code(country)
    options = zones_of(code) if code else ()
    if university_key:
        row = connection.execute(
            "SELECT zone FROM university_timezones WHERE user_id = ? AND university_key = ?",
            (user_id, university_key),
        ).fetchone()
        if row is not None:
            return ZoneChoice(str(row[0]), "confirmed", code, options)
    default = single_zone(code) if code else None
    if default:
        return ZoneChoice(default, "country", code, options)
    return ZoneChoice(None, None, code, options)


def zone_for(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    university_key: str | None,
    country: str | None,
) -> tzinfo | None:
    picked = choice(connection, user_id=user_id, university_key=university_key, country=country)
    return ZoneInfo(picked.zone) if picked.zone else None


def confirm(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    university_key: str,
    country: str | None,
    zone: str,
) -> None:
    """Store the student's choice of zone for one university."""

    code = country_code(country)
    allowed = zones_of(code) if code else ()
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SendError("that is not a known timezone.", code="invalid_timezone") from exc
    if allowed and zone not in allowed:
        raise SendError(
            "choose one of the timezones of the university's country.", code="invalid_timezone"
        )
    with db.transaction(connection):
        connection.execute(
            "INSERT INTO university_timezones (user_id, university_key, zone, confirmed_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (user_id, university_key) DO UPDATE SET "
            "zone = excluded.zone, confirmed_at = excluded.confirmed_at",
            (user_id, university_key, zone, db.utc_now()),
        )


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, str]]:
    return [
        {"university": str(row[0]), "zone": str(row[1]), "confirmed_at": str(row[2])}
        for row in connection.execute(
            "SELECT university_key, zone, confirmed_at FROM university_timezones "
            "WHERE user_id = ? ORDER BY university_key",
            (user_id,),
        )
    ]
