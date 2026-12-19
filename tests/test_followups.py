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
    # Reply tracking has covered the account since before the email went out (QA B1).
    connection.execute(
        "UPDATE connected_email_accounts SET reply_tracking = 1, tracking_since = ?",
        ((at - timedelta(days=1)).isoformat(),),
    )
    run(connection, tmp_path, at, FakeGoogle(send=(200, {"id": "g1", "threadId": "T1"})))
    connection.execute("UPDATE email_sends SET rfc_message_id = ? WHERE id = ?", (RFC, send.id))
    return user, draft_id, send.id


def checked(connection: sqlite3.Connection, at: datetime) -> None:
    """A full reply check just happened."""

    connection.execute("UPDATE connected_email_accounts SET reply_ok_at = ?", (at.isoformat(),))


def prepare(
    connection: sqlite3.Connection, tmp_path: Path, at: datetime, *, fresh: bool = True
) -> list[followups.Outcome]:
    if fresh:
        checked(connection, at)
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


# --------------------------------------------------------------------------- #
# QA review of #78
# --------------------------------------------------------------------------- #

DUE = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)


def test_b1_no_follow_up_without_reply_tracking_covering_the_email(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    sent(connection, tmp_path)
    connection.execute("UPDATE connected_email_accounts SET reply_tracking = 0")

    assert [(o.status, o.reason) for o in prepare(connection, tmp_path, DUE)] == [
        ("skipped", "not_tracked")
    ]


def test_b1_tracking_started_after_the_email_never_counts(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    sent(connection, tmp_path)
    connection.execute(
        "UPDATE connected_email_accounts SET tracking_since = ?",
        ((MONDAY + timedelta(hours=1)).isoformat(),),
    )

    assert [o.reason for o in prepare(connection, tmp_path, DUE)] == ["not_tracked"]


def test_b1_a_stale_check_waits_without_recording(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    sent(connection, tmp_path)
    checked(connection, DUE - timedelta(hours=3))

    outcomes = prepare(connection, tmp_path, DUE, fresh=False)

    assert outcomes == []  # a stale account is left out of the query (QA R3)
    assert connection.execute("SELECT COUNT(*) FROM follow_ups").fetchone()[0] == 0
    assert [o.status for o in prepare(connection, tmp_path, DUE + timedelta(hours=1))] == [
        "prepared"
    ]


def test_b2_old_emails_are_not_followed_up(connection: sqlite3.Connection, tmp_path: Path) -> None:
    sent(connection, tmp_path)

    assert [
        (o.status, o.reason) for o in prepare(connection, tmp_path, MONDAY + timedelta(days=31))
    ] == [("skipped", "too_old")]


def test_b2_a_return_date_extends_the_age_limit(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, send_id = sent(connection, tmp_path)
    reply(connection, user, send_id, "out_of_office", return_date="2027-02-20")

    assert [
        o.status for o in prepare(connection, tmp_path, datetime(2027, 2, 22, 8, 0, tzinfo=UTC))
    ] == ["prepared"]


def test_b3_only_one_follow_up_can_be_sent_even_after_an_edit(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from research_inter_bridge.errors import SendError

    base = datetime.now(UTC)
    user, draft_id, _ = sent(connection, tmp_path, base)
    at = base + timedelta(days=10)
    prepare(connection, tmp_path, at)
    approve_and_queue(connection, user, draft_id, at)
    run(
        connection,
        tmp_path,
        at + LATER + timedelta(minutes=5),
        FakeGoogle(send=(200, {"id": "g2", "threadId": "T1"})),
    )
    current = drafts.get_draft(connection, user_id=user, draft_id=draft_id).current
    drafts.edit(
        connection,
        user_id=user,
        draft_id=draft_id,
        subject=current.subject,
        body=current.body + "\nThanks.",
    )

    with pytest.raises(SendError) as excinfo:
        approve_and_queue(connection, user, draft_id, at + timedelta(hours=1))

    assert excinfo.value.code == "follow_up_already_sent"


def test_b4_an_absurd_return_date_is_ignored_and_a_bad_row_never_stops_the_rest(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert reply_check._return_iso((9999, 12, 31), MONDAY) is None
    assert followups._sane_return("9999-12-31", MONDAY) is None
    user, _, send_id = sent(connection, tmp_path)
    reply(connection, user, send_id, "out_of_office", return_date="9999-12-31")
    assert [o.status for o in prepare(connection, tmp_path, DUE)] == ["prepared"]

    calls: list[int] = []

    def boom(connection, row, moment, closures):  # type: ignore[no-untyped-def]
        calls.append(int(row["id"]))
        raise OverflowError("date value out of range")

    connection.execute("DELETE FROM follow_ups")
    monkeypatch.setattr(followups, "_prepare_one", boom)
    assert prepare(connection, tmp_path, DUE) == []  # logged, not raised
    assert calls == [send_id]


def test_b5_the_salutation_and_signature_follow_the_first_email(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, _ = sent(connection, tmp_path)
    connection.execute("UPDATE faculty_members SET title = 'Research Scientist'")
    connection.execute(
        "UPDATE student_profiles SET preferred_name = 'Ash' WHERE user_id = ?", (user,)
    )

    prepare(connection, tmp_path, DUE)

    body = drafts.get_draft(connection, user_id=user, draft_id=draft_id).current.body
    assert body.startswith("Dear Jane Doe,") and body.endswith("Best regards,\nAsh")


def test_b6_the_thread_id_is_used_only_from_the_same_mailbox(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    _, _, send_id = sent(connection, tmp_path)
    account = connection.execute(
        "SELECT sender_account_id FROM email_sends WHERE id = ?", (send_id,)
    ).fetchone()[0]

    assert followups.thread_headers(connection, send_id, account) == (RFC, "T1")
    assert followups.thread_headers(connection, send_id, account + 1) == (RFC, None)


def test_n1_one_universitys_closure_does_not_delay_others() -> None:
    closure = followups.schedule.Closure(
        start=date(2027, 1, 12), end=date(2027, 2, 3), label="x", university="other university"
    )
    assert (
        followups.due_at(
            MONDAY, BERLIN, country_code="DE", university="example university", closures=(closure,)
        )
        == DUE
    )
    later = followups.due_at(
        MONDAY, BERLIN, country_code="DE", university="other university", closures=(closure,)
    )
    assert later > DUE


def test_n2_a_reply_to_any_email_to_that_professor_suppresses_it(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, send_id = sent(connection, tmp_path)
    connection.execute(
        "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
        "status, send_after, created_at, updated_at, claimed_at) "
        "VALUES (?, ?, 0, 'old', '<old@x>', 'sent', 't', 't', 't', ?)",
        (user, draft_id, (MONDAY - timedelta(days=60)).isoformat()),
    )
    other = int(connection.execute("SELECT MAX(id) FROM email_sends").fetchone()[0])
    reply(connection, user, other, "positive")

    assert followups.blocking_reason(connection, user_id=user, send_id=send_id) == "reply_received"


def test_n6_the_candidate_query_uses_the_claimed_index(connection: sqlite3.Connection) -> None:
    plan = " ".join(
        str(tuple(r))
        for r in connection.execute(
            "EXPLAIN QUERY PLAN SELECT s.id FROM email_sends AS s WHERE s.claimed_at IS NOT NULL "
            "AND s.claimed_at >= ? AND s.claimed_at <= ? AND s.status = 'sent'",
            ("a", "b"),
        )
    )
    assert "claimed" in plan


def test_r1_a_failed_fetch_keeps_the_cursor_and_is_not_a_full_check(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from tests.test_reply_check import FakeGmail, added, check, tracked
    from tests.test_reply_check import reply as reply_message

    user, account, message_id = tracked(connection, tmp_path)
    connection.execute("UPDATE connected_email_accounts SET reply_ok_at = NULL")
    gmail = FakeGmail()
    gmail.history = [added(("m1", "T1", ["INBOX"]))]
    real = gmail.__call__
    fails = {"n": 1}

    def flaky(url, headers, timeout):  # type: ignore[no-untyped-def]
        if "messages/m1" in url and "format=full" in url and fails["n"]:
            fails["n"] -= 1
            return 503, {}
        return real(url, headers, timeout)

    gmail.messages["m1"] = reply_message("m1", "T1", message_id)
    first = check(connection, tmp_path, user, account, flaky)  # type: ignore[arg-type]
    row = connection.execute(
        "SELECT history_id, reply_ok_at FROM connected_email_accounts"
    ).fetchone()
    assert first.status == "incomplete" and tuple(row) == ("1000", None)

    second = check(connection, tmp_path, user, account, flaky, now=MONDAY + timedelta(minutes=20))  # type: ignore[arg-type]
    assert second.processed == 1
    assert (
        connection.execute("SELECT history_id FROM connected_email_accounts").fetchone()[0]
        == "1010"
    )


def test_r1_repeated_failures_move_on_but_restart_coverage(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_reply_check import FakeGmail, added, check, tracked

    monkeypatch.setattr(reply_check, "MAX_FAIL_STREAK", 2)
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [added(("m1", "T1", ["INBOX"]))]
    real = gmail.__call__

    def broken(url, headers, timeout):  # type: ignore[no-untyped-def]
        return (503, {}) if "messages/m1" in url else real(url, headers, timeout)

    check(connection, tmp_path, user, account, broken)  # type: ignore[arg-type]
    check(connection, tmp_path, user, account, broken, now=MONDAY + timedelta(minutes=20))  # type: ignore[arg-type]

    row = connection.execute(
        "SELECT history_id, tracking_since, reply_fail_streak FROM connected_email_accounts"
    ).fetchone()
    assert row[0] == "1010" and row[2] == 0
    assert (
        row[1] == (MONDAY + timedelta(minutes=20)).isoformat()
    )  # earlier emails are no longer covered


def test_r2_skip_cancels_a_queued_follow_up_and_claim_refuses_it(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from research_inter_bridge.errors import SendError

    base = datetime.now(UTC)
    user, draft_id, _ = sent(connection, tmp_path, base)
    at = base + timedelta(days=10)
    prepare(connection, tmp_path, at)
    queued_send = approve_and_queue(connection, user, draft_id, at)

    followups.skip(connection, user_id=user, draft_id=draft_id)

    row = connection.execute(
        "SELECT status, error_code FROM email_sends WHERE id = ?", (queued_send.id,)
    ).fetchone()
    assert tuple(row) == ("cancelled", "follow_up_skipped")
    with pytest.raises(SendError) as excinfo:
        followups.skip(connection, user_id=user, draft_id=draft_id)
    assert excinfo.value.code == "follow_up_missing"


def test_r2_skip_is_too_late_once_sent(connection: sqlite3.Connection, tmp_path: Path) -> None:
    from research_inter_bridge.errors import SendError

    base = datetime.now(UTC)
    user, draft_id, _ = sent(connection, tmp_path, base)
    at = base + timedelta(days=10)
    prepare(connection, tmp_path, at)
    approve_and_queue(connection, user, draft_id, at)
    run(
        connection,
        tmp_path,
        at + LATER + timedelta(minutes=5),
        FakeGoogle(send=(200, {"id": "g2", "threadId": "T1"})),
    )

    with pytest.raises(SendError) as excinfo:
        followups.skip(connection, user_id=user, draft_id=draft_id)
    assert excinfo.value.code == "too_late"
    assert connection.execute("SELECT status FROM follow_ups").fetchone()[0] == "prepared"


def test_r3_a_stale_account_never_blocks_a_healthy_students_follow_up(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(followups, "PAGE", 2)
    user, _, send_id = sent(connection, tmp_path)
    account = connection.execute(
        "SELECT sender_account_id FROM email_sends WHERE id = ?", (send_id,)
    ).fetchone()[0]
    # Three older emails from another (stale) account of the same student.
    connection.execute(
        "INSERT INTO connected_email_accounts (user_id, provider, google_sub, email, "
        "refresh_token_enc, scopes, "
        "connected_at, updated_at, reply_tracking, tracking_since, needs_reauth) "
        "VALUES (?, 'gmail', 'stale', 's@gmail.com', 'x', 's', 't', 't', 1, '2026-01-01', 1)",
        (user,),
    )
    stale = int(connection.execute("SELECT MAX(id) FROM connected_email_accounts").fetchone()[0])
    for n in range(3):
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
            "status, "
            "send_after, created_at, updated_at, claimed_at, sender_account_id) "
            "SELECT user_id, draft_id, version_no, ?, ?, 'sent', 't', 't', 't', ?, ? "
            "FROM email_sends WHERE id = ?",
            (
                f"h{n}",
                f"<s{n}@x>",
                (MONDAY - timedelta(days=5, minutes=n)).isoformat(),
                stale,
                send_id,
            ),
        )
    connection.execute(
        "UPDATE connected_email_accounts SET reply_ok_at = ? WHERE id = ?",
        (DUE.isoformat(), account),
    )

    outcomes = followups.prepare_due(connection, settings(tmp_path), now=DUE)

    assert [(o.send_id, o.status) for o in outcomes] == [(send_id, "prepared")]


def test_k1_a_skipped_follow_up_cannot_be_queued(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from research_inter_bridge.errors import SendError

    base = datetime.now(UTC)
    user, draft_id, _ = sent(connection, tmp_path, base)
    at = base + timedelta(days=10)
    prepare(connection, tmp_path, at)
    followups.skip(connection, user_id=user, draft_id=draft_id)

    with pytest.raises(SendError) as excinfo:
        approve_and_queue(connection, user, draft_id, at)
    assert excinfo.value.code == "follow_up_skipped"
