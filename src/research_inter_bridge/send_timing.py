"""Timing advice for one draft: the recipient's zone, now, and the recommended slot.

Glue between drafts, the faculty cache, :mod:`timezones` and :mod:`schedule`
(Phase 10h, ADR-029). Nothing here blocks a send; it only informs the choice
between "Send now" and "Send at the recommended time".
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from . import drafts, schedule, sendpolicy, timezones
from . import faculty as faculty_service
from .config import Settings
from .errors import SendError


@dataclass(frozen=True, slots=True)
class Timing:
    zone: str | None
    zone_source: str | None
    country_code: str | None
    zone_options: tuple[str, ...]
    #: Pre-selected in the picker for a multi-zone country (still confirmed).
    suggested_zone: str | None
    university_key: str | None
    country: str | None
    recipient_now: datetime | None
    #: Why sending right now is not recommended (empty when it is fine).
    advice_now: tuple[str, ...]
    recommended_at: datetime | None
    recommended_reasons: tuple[str, ...]


def _recipient(
    connection: sqlite3.Connection, user_id: int, draft_id: int, now: datetime
) -> tuple[str | None, str | None]:
    draft = drafts.get_draft(connection, user_id=user_id, draft_id=draft_id)
    try:
        member = faculty_service.get_faculty(connection, draft.target_id, now=now)
    except Exception:  # noqa: BLE001 - unknown institution: no zone, nothing guessed
        return None, None
    return sendpolicy.normalise_university(member.institution), member.country


def timing(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    draft_id: int,
    now: datetime | None = None,
) -> Timing:
    moment = now or datetime.now(UTC)
    university, country = _recipient(connection, user_id, draft_id, moment)
    picked = timezones.choice(
        connection, user_id=user_id, university_key=university, country=country
    )
    if picked.zone is None:
        return Timing(
            None,
            None,
            picked.country_code,
            picked.options,
            timezones.suggested_zone(picked.country_code),
            university,
            country,
            None,
            (),
            None,
            (),
        )
    zone = ZoneInfo(picked.zone)
    closures = schedule.load_closures(settings.closures_file)
    slot = schedule.recommend(
        moment, zone, country_code=picked.country_code, university=university, closures=closures
    )
    return Timing(
        zone=picked.zone,
        zone_source=picked.source,
        country_code=picked.country_code,
        zone_options=picked.options,
        suggested_zone=None,
        university_key=university,
        country=country,
        recipient_now=moment.astimezone(zone),
        advice_now=() if slot.at == moment else slot.reasons,
        recommended_at=slot.at,
        recommended_reasons=slot.reasons,
    )


def confirm_zone(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    zone: str,
    now: datetime | None = None,
) -> None:
    university, country = _recipient(connection, user_id, draft_id, now or datetime.now(UTC))
    if university is None:
        raise SendError(
            "the professor's university is unknown, so no timezone can be stored.",
            code="invalid_timezone",
        )
    timezones.confirm(
        connection, user_id=user_id, university_key=university, country=country, zone=zone
    )


def recommended_send_at(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    draft_id: int,
    now: datetime | None = None,
) -> datetime:
    """The slot for "Send at the recommended time"; refused without a known zone."""

    advice = timing(connection, settings, user_id=user_id, draft_id=draft_id, now=now)
    if advice.recommended_at is None:
        raise SendError(
            "confirm the professor's timezone first, or send now.", code="send_timezone_needed"
        )
    return advice.recommended_at
