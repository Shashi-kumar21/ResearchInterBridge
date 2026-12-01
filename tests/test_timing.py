"""Phase 10h: recipient timezones and recommended send times (ADR-029)."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, drafts, schedule, send_timing, sends, timezones
from research_inter_bridge import faculty as fac
from research_inter_bridge.auth import export_account_data
from research_inter_bridge.errors import SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_drafts import professor, student
from tests.test_gmail_oauth import settings
from tests.test_send_worker import api  # noqa: F401 - fixture

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


# --------------------------------------------------------------------------- #
# zones
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("country", "code", "zone"),
    [
        ("Germany", "DE", "Europe/Berlin"),
        ("India", "IN", "Asia/Kolkata"),
        ("Japan", "JP", "Asia/Tokyo"),
        ("UK", "GB", "Europe/London"),
        ("South Korea", "KR", "Asia/Seoul"),
        ("China", "CN", "Asia/Shanghai"),
        ("de", "DE", "Europe/Berlin"),
        ("United States", "US", None),
        ("USA", "US", None),
        ("Spain", "ES", None),
        ("Australia", "AU", None),
    ],
)
def test_country_defaults_only_for_single_zone_countries(
    country: str, code: str, zone: str | None
) -> None:
    assert timezones.country_code(country) == code
    assert timezones.single_zone(code) == zone


def test_unknown_countries_get_no_zone() -> None:
    assert timezones.country_code("Atlantis") is None
    assert timezones.country_code("") is None


def test_a_multi_zone_university_is_confirmed_once_per_user(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = student(connection, tmp_path)
    key = "stanford university"
    before = timezones.choice(connection, user_id=user, university_key=key, country="United States")
    assert before.zone is None and "America/Los_Angeles" in before.options

    with pytest.raises(SendError):
        timezones.confirm(
            connection,
            user_id=user,
            university_key=key,
            country="United States",
            zone="Europe/Berlin",
        )
    with pytest.raises(SendError):
        timezones.confirm(
            connection, user_id=user, university_key=key, country=None, zone="Mars/Base"
        )
    timezones.confirm(
        connection,
        user_id=user,
        university_key=key,
        country="United States",
        zone="America/Los_Angeles",
    )

    after = timezones.choice(connection, user_id=user, university_key=key, country="United States")
    assert (after.zone, after.source) == ("America/Los_Angeles", "confirmed")
    other = student(connection, tmp_path, email="ravi@example.edu")
    assert (
        timezones.choice(connection, user_id=other, university_key=key, country="US").zone is None
    )
    exported = export_account_data(connection, user)["university_timezones"]
    assert exported == [
        {
            "university": key,
            "zone": "America/Los_Angeles",
            "confirmed_at": exported[0]["confirmed_at"],
        }
    ]
    connection.execute("DELETE FROM users WHERE id = ?", (user,))
    assert connection.execute("SELECT COUNT(*) FROM university_timezones").fetchone()[0] == 0


# --------------------------------------------------------------------------- #
# recommended slots
# --------------------------------------------------------------------------- #


def test_inside_the_window_now_is_recommended() -> None:
    now = datetime(2027, 1, 6, 10, 0, tzinfo=UTC)  # Wednesday 11:00 Berlin

    assert schedule.recommend(now, BERLIN, country_code="DE") == schedule.Slot(at=now, reasons=())
    assert schedule.advice_now(now, BERLIN, country_code="DE") == ()


def test_evenings_weekends_december_and_holidays_are_advised_against() -> None:
    friday_evening = datetime(2027, 1, 8, 18, 0, tzinfo=UTC)
    slot = schedule.recommend(friday_evening, BERLIN, country_code="DE")
    assert slot.at == datetime(2027, 1, 11, 8, 0, tzinfo=UTC)  # Monday 09:00 CET
    assert slot.reasons == ("after working hours", "weekend")

    december = schedule.recommend(datetime(2026, 12, 7, 10, tzinfo=UTC), BERLIN, country_code="DE")
    assert december.at == datetime(2027, 1, 4, 8, 0, tzinfo=UTC)
    assert december.reasons[0].startswith("December")
    assert "public holiday: New Year's Day" in december.reasons  # English on every runner

    easter_monday = schedule.recommend(
        datetime(2027, 3, 29, 9, tzinfo=UTC), BERLIN, country_code="DE"
    )
    assert easter_monday.reasons == ("public holiday: Easter Monday",)
    assert easter_monday.at == datetime(2027, 3, 30, 7, 0, tzinfo=UTC)  # 09:00 CEST, after DST


def test_dst_overlap_and_gap_days_keep_slots_inside_working_hours() -> None:
    # 2027-10-31 03:00 CEST -> 02:00 CET (overlap); from inside the repeated hour.
    overlap = datetime(2027, 10, 31, 0, 30, tzinfo=UTC)  # 02:30 CEST, first pass
    assert schedule.recommend(overlap, BERLIN).at == datetime(2027, 11, 1, 8, 0, tzinfo=UTC)
    # Havana switches at midnight (00:00 -> 01:00), a gap on the day itself.
    havana = ZoneInfo("America/Havana")
    gap_day = datetime(2027, 3, 14, 4, 30, tzinfo=UTC)
    slot = schedule.recommend(gap_day, havana).at.astimezone(havana)
    assert slot.weekday() < 5 and 9 <= slot.hour < 17


def test_any_recommended_slot_is_a_weekday_in_working_hours_outside_december() -> None:
    rng = random.Random(1029)
    zones = [
        "Europe/Berlin",
        "America/New_York",
        "Asia/Kolkata",
        "Australia/Sydney",
        "America/Sao_Paulo",
    ]
    for _ in range(300):
        zone = ZoneInfo(rng.choice(zones))
        now = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=rng.randrange(0, 60 * 24 * 730))
        local = schedule.recommend(now, zone).at.astimezone(zone)
        assert local.weekday() < 5 and 9 <= local.hour < 17 and local.month != 12
        assert schedule.recommend(now, zone).at >= now


def test_configured_closures_are_advice_with_their_label(tmp_path: Path) -> None:
    path = tmp_path / "closures.json"
    path.write_text(
        json.dumps(
            [{"start": "2027-08-02", "end": "2027-08-13", "label": "Summer break", "country": "DE"}]
        ),
        encoding="utf-8",
    )
    closures = schedule.load_closures(path)

    slot = schedule.recommend(
        datetime(2027, 8, 2, 9, tzinfo=UTC), BERLIN, country_code="DE", closures=closures
    )

    assert slot.at == datetime(2027, 8, 16, 7, 0, tzinfo=UTC)
    assert "closure: Summer break" in slot.reasons
    assert schedule.load_closures(tmp_path / "missing.json") == ()


def test_holidays_are_loaded_lazily_per_country() -> None:
    code = (
        "import sys; import research_inter_bridge.schedule as s; "
        "assert 'holidays' not in sys.modules; "
        "s.holiday_name('DE', __import__('datetime').date(2027, 1, 1)); "
        "assert 'holidays' in sys.modules"
    )
    src = str(Path(schedule.__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": src},
    )
    assert result.returncode == 0, result.stderr
    schedule._holidays.cache_clear()
    schedule.holiday_name("DE", datetime(2027, 1, 1).date())
    schedule.holiday_name("DE", datetime(2027, 5, 1).date())
    assert schedule._holidays.cache_info().misses == 1


def test_an_uncovered_country_gets_no_invented_holidays() -> None:
    assert schedule.holiday_name("ZZ", datetime(2027, 1, 1).date()) is None


# --------------------------------------------------------------------------- #
# per-draft timing and scheduled sends
# --------------------------------------------------------------------------- #


def test_timing_needs_a_confirmed_zone_for_a_multi_zone_country(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(
        connection,
        fac.FacultyQuery(country="United States"),
        country="United States",
        institution="Stanford University",
    )
    user = student(connection, tmp_path)
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    config = settings(tmp_path)

    before = send_timing.timing(connection, config, user_id=user, draft_id=draft.id)
    assert (
        before.zone is None
        and before.recommended_at is None
        and "America/New_York" in before.zone_options
    )
    with pytest.raises(SendError) as excinfo:
        send_timing.recommended_send_at(connection, config, user_id=user, draft_id=draft.id)
    assert excinfo.value.code == "send_timezone_needed"

    send_timing.confirm_zone(
        connection, user_id=user, draft_id=draft.id, zone="America/Los_Angeles"
    )
    after = send_timing.timing(connection, config, user_id=user, draft_id=draft.id)
    assert (after.zone, after.zone_source) == ("America/Los_Angeles", "confirmed")
    assert after.recommended_at is not None


def test_scheduled_send_is_queued_for_the_slot_and_cancellable(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from tests.test_send_worker import queued

    now = datetime(2027, 1, 8, 18, 0, tzinfo=UTC)  # Friday evening in Berlin
    user, draft_id, first = queued(connection, tmp_path, now)
    sends.cancel(connection, user_id=user, send_id=first.id, now=now)
    slot = send_timing.recommended_send_at(
        connection, settings(tmp_path), user_id=user, draft_id=draft_id, now=now
    )

    scheduled = sends.queue(connection, user_id=user, draft_id=draft_id, now=now, send_at=slot)

    assert datetime.fromisoformat(scheduled.send_after) == datetime(2027, 1, 11, 8, 0, tzinfo=UTC)
    cancelled = sends.cancel(
        connection, user_id=user, send_id=scheduled.id, now=now + timedelta(days=2)
    )
    assert cancelled.status == "cancelled"
    with pytest.raises(SendError) as excinfo:
        sends.queue(
            connection, user_id=user, draft_id=draft_id, now=now, send_at=now + timedelta(days=91)
        )
    assert excinfo.value.code == "send_schedule_invalid"


def test_timing_and_timezone_routes(api: tuple[TestClient, int]) -> None:  # noqa: F811
    client, draft_id = api

    timing = client.get(f"/api/drafts/{draft_id}/timing")
    assert timing.status_code == 200, timing.text
    body = timing.json()
    assert (body["zone"], body["zone_source"], body["country_code"]) == (
        "Europe/Berlin",
        "country",
        "DE",
    )
    assert body["zone_options"] == [] and body["recommended_at"] is not None

    scheduled = client.post(f"/api/drafts/{draft_id}/send", json={"when": "recommended"})
    assert scheduled.status_code == 202, scheduled.text
    assert datetime.fromisoformat(scheduled.json()["send_after"]) >= datetime.fromisoformat(
        body["recommended_at"]
    )

    refused = client.put(f"/api/drafts/{draft_id}/timezone", json={"zone": "America/New_York"})
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "invalid_timezone"


def test_a_closures_file_is_validated_at_start_up(tmp_path: Path) -> None:
    from research_inter_bridge.errors import ConfigError

    good = tmp_path / "ok.json"
    good.write_text(
        '[{"start": "2027-08-01", "end": "2027-08-31", "label": "Summer"}]', encoding="utf-8"
    )
    assert settings(tmp_path, closures_file=good).closures_file == good
    for name, text in (
        ("bad.json", "not json"),
        ("rev.json", '[{"start": "2027-08-31", "end": "2027-08-01"}]'),
        ("key.json", '[{"end": "2027-08-01"}]'),
    ):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError):
            settings(tmp_path, closures_file=path)
    with pytest.raises(ConfigError):
        settings(tmp_path, closures_file=tmp_path / "missing.json")


def test_spain_suggests_the_capitals_zone_but_still_asks(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(
        connection,
        fac.FacultyQuery(country="Spain"),
        country="Spain",
        institution="Universidad de Granada",
    )
    user = student(connection, tmp_path)
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)

    advice = send_timing.timing(connection, settings(tmp_path), user_id=user, draft_id=draft.id)

    assert advice.zone is None and advice.suggested_zone == "Europe/Madrid"
