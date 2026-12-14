"""Phase 11d: one follow-up after three recipient-local working days (ADR-031)."""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes
from email.policy import default
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from research_inter_bridge import db, drafts, followups, reply_check, sends, suppression
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_gmail_send import FakeGoogle
from tests.test_send_worker import LATER, queued, run, settings

BERLIN = ZoneInfo("Europe/Berlin")
MONDAY = datetime(2027, 1, 11, 9, 0, tzinfo=UTC)  # 10:00 in Berlin
RFC = "<CAG+gmail.sent.id@mail.gmail.com>"


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def sent(
    connection: sqlite3.Connection, tmp_path: Path, at: datetime = MONDAY
) -> tuple[int, int, int]:
    """An email to a professor in Germany, sent at ``at`` (default Monday 11 January 2027)."""

    user, draft_id, send = queued(connection, tmp_path, at - LATER)
    run(connection, tmp_path, at, FakeGoogle(send=(200, {"id": "g1", "threadId": "T1"})))
    connection.execute("UPDATE email_sends SET rfc_message_id = ? WHERE id = ?", (RFC, send.id))
    return user, draft_id, send.id


def prepare(
    connection: sqlite3.Connection, tmp_path: Path, at: datetime
) -> list[followups.Outcome]:
    return followups.prepare_due(connection, settings(tmp_path), now=at)


def reply(
    connection: sqlite3.Connection, user: int, send_id: int, cls: str, **extra: object
) -> None:
    connection.execute(
        "INSERT INTO email_replies (user_id, send_id, gmail_message_id, class, confidence, "
        "received_at, created_at, return_date) VALUES (?, ?, ?, ?, 0.9, 't', 't', ?)",
        (user, send_id, f"r-{cls}-{send_id}", cls, extra.get("return_date")),
    )


# --------------------------------------------------------------------------- #
# timing
# --------------------------------------------------------------------------- #


def test_three_working_days_then_the_next_morning() -> None:
    assert followups.due_at(MONDAY, BERLIN, country_code="DE") == datetime(
        2027, 1, 15, 8, 0, tzinfo=UTC
    )
    friday = datetime(2027, 1, 15, 15, 0, tzinfo=UTC)  # Mon, Tue, Wed count; due Thu
    assert followups.due_at(friday, BERLIN, country_code="DE") == datetime(
        2027, 1, 21, 8, 0, tzinfo=UTC
    )


def test_holidays_are_skipped() -> None:
    # Good Friday 26 March and Easter Monday 29 March 2027 are German holidays.
    tuesday = datetime(2027, 3, 23, 9, 0, tzinfo=UTC)
    assert followups.due_at(tuesday, BERLIN, country_code="DE") == datetime(
        2027, 3, 31, 7, 0, tzinfo=UTC
    )


def test_an_out_of_office_return_date_moves_the_follow_up() -> None:
    due = followups.due_at(MONDAY, BERLIN, country_code="DE", return_date=date(2027, 1, 20))
    assert due == datetime(2027, 1, 21, 8, 0, tzinfo=UTC)


def test_return_dates_resolve_to_the_next_occurrence() -> None:
    received = datetime(2027, 12, 20, tzinfo=UTC)
    assert reply_check._return_iso((1, 7), received) == "2028-01-07"
    assert reply_check._return_iso((2027, 12, 28), received) == "2027-12-28"
    assert reply_check._return_iso((2, 30), received) is None


# --------------------------------------------------------------------------- #
# preparing
# --------------------------------------------------------------------------- #


def test_exactly_one_follow_up_is_prepared_when_due(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, send_id = sent(connection, tmp_path)

    assert [
        o.status for o in prepare(connection, tmp_path, datetime(2027, 1, 15, 7, 59, tzinfo=UTC))
    ] == ["not_due"]
    outcomes = prepare(connection, tmp_path, datetime(2027, 1, 15, 8, 0, tzinfo=UTC))

    assert [(o.status, o.draft_id) for o in outcomes] == [("prepared", draft_id)]
    draft = drafts.get_draft(connection, user_id=user, draft_id=draft_id)
    version = draft.current
    original = draft.history[1]
    assert version.follow_up_of_send_id == send_id and draft.approval is None
    assert version.subject == f"Re: {original.subject}"
    assert version.body.startswith("Dear Professor Jane Doe,")
    assert "my email of 11 January 2027" in version.body and version.body.endswith("Asha Rao")
    assert version.recipient == original.recipient and version.cv_version_id is None
    assert version.sender_account_id == original.sender_account_id
    # The follow-up passes lint: "Re:" is allowed and no new reference is needed.
    blocking = [
        f.code
        for f in drafts.lint_draft(connection, user_id=user, draft_id=draft_id, require_sender=True)
        if f.level == "block"
    ]
    assert blocking == []

    assert prepare(connection, tmp_path, datetime(2027, 1, 20, tzinfo=UTC)) == []
    assert connection.execute("SELECT COUNT(*) FROM follow_ups").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO follow_ups (user_id, send_id, draft_id, due_at, status, created_at) "
            "VALUES (?, ?, ?, 't', 'prepared', 't')",
            (user, send_id, draft_id),
        )


@pytest.mark.parametrize(
    ("cls", "reason"),
    [
        ("positive", "reply_received"),
        ("needs_review", "reply_received"),
        ("bounce", "bounced"),
        ("rejection", "rejection"),
        ("stop", "stop"),
    ],
)
def test_a_reply_bounce_rejection_or_stop_suppresses_it(
    connection: sqlite3.Connection, tmp_path: Path, cls: str, reason: str
) -> None:
    user, _, send_id = sent(connection, tmp_path)
    reply(connection, user, send_id, cls)

    outcomes = prepare(connection, tmp_path, datetime(2027, 1, 16, tzinfo=UTC))

    assert [(o.status, o.reason) for o in outcomes] == [("suppressed", reason)]
    assert connection.execute("SELECT status, reason FROM follow_ups").fetchone()[:] == (
        "suppressed",
        reason,
    )


def test_out_of_office_is_not_a_reply_but_moves_the_date(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, send_id = sent(connection, tmp_path)
    reply(connection, user, send_id, "out_of_office", return_date="2027-01-20")

    assert [o.status for o in prepare(connection, tmp_path, datetime(2027, 1, 18, tzinfo=UTC))] == [
        "not_due"
    ]
    assert [
        o.status for o in prepare(connection, tmp_path, datetime(2027, 1, 21, 8, 0, tzinfo=UTC))
    ] == ["prepared"]


def test_a_suppressed_address_or_a_changed_draft_stops_it(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, _ = sent(connection, tmp_path)
    current = drafts.get_draft(connection, user_id=user, draft_id=draft_id).current
    drafts.edit(connection, user_id=user, draft_id=draft_id, subject="New idea", body=current.body)

    assert [
        (o.status, o.reason)
        for o in prepare(connection, tmp_path, datetime(2027, 1, 16, tzinfo=UTC))
    ] == [("skipped", "draft_changed")]

    connection.execute("DELETE FROM follow_ups")
    connection.execute(
        "DELETE FROM draft_versions WHERE draft_id = ? AND subject = 'New idea'", (draft_id,)
    )
    suppression.add(connection, user_id=user, address=current.recipient or "")
    assert [o.reason for o in prepare(connection, tmp_path, datetime(2027, 1, 16, tzinfo=UTC))] == [
        "recipient_suppressed"
    ]


# --------------------------------------------------------------------------- #
# sending
# --------------------------------------------------------------------------- #


def approve_and_queue(
    connection: sqlite3.Connection, user: int, draft_id: int, at: datetime
) -> sends.Send:
    draft = drafts.get_draft(connection, user_id=user, draft_id=draft_id)
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft_id,
        version_no=draft.current.version_no,
        require_sender=True,
    )
    return sends.queue(connection, user_id=user, draft_id=draft_id, now=at)


def test_the_follow_up_is_sent_in_the_same_thread(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    base = datetime.now(UTC)
    user, draft_id, _ = sent(connection, tmp_path, base)
    at = base + timedelta(days=10)  # well past the 3 working days
    prepare(connection, tmp_path, at)
    follow = approve_and_queue(connection, user, draft_id, at)
    google = FakeGoogle(send=(200, {"id": "g2", "threadId": "T1"}))

    run(connection, tmp_path, at + LATER + timedelta(minutes=5), google)

    body = json.loads(google.calls[-1][1])
    assert body["threadId"] == "T1"
    message = message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=default)
    assert message["In-Reply-To"] == RFC and message["References"] == RFC
    assert message["Subject"].startswith("Re: ")
    assert (
        connection.execute("SELECT status FROM email_sends WHERE id = ?", (follow.id,)).fetchone()[
            0
        ]
        == "sent"
    )

    # A follow-up is never followed up.
    assert prepare(connection, tmp_path, base + timedelta(days=20)) == []


def test_a_reply_after_preparing_cancels_the_follow_up_at_claim(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    base = datetime.now(UTC)
    user, draft_id, send_id = sent(connection, tmp_path, base)
    at = base + timedelta(days=10)  # well past the 3 working days
    prepare(connection, tmp_path, at)
    follow = approve_and_queue(connection, user, draft_id, at)
    reply(connection, user, send_id, "positive")
    google = FakeGoogle()

    run(connection, tmp_path, at + LATER + timedelta(minutes=5), google)

    row = connection.execute(
        "SELECT status, error_code FROM email_sends WHERE id = ?", (follow.id,)
    ).fetchone()
    assert tuple(row) == ("cancelled", "follow_up_suppressed")
    assert not [c for c in google.calls if "messages/send" in c[0]]


def test_follow_ups_are_exported(connection: sqlite3.Connection, tmp_path: Path) -> None:
    from research_inter_bridge.auth import export_account_data

    user, _, send_id = sent(connection, tmp_path)
    prepare(connection, tmp_path, datetime(2027, 1, 16, tzinfo=UTC))

    exported = export_account_data(connection, user)["follow_ups"]
    assert exported[0]["send_id"] == send_id and exported[0]["status"] == "prepared"
