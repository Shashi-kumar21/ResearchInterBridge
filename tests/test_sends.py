"""Phase 10a: send queue, caps, idempotency, undo and one Gmail per student (ADR-028)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_inter_bridge import db, drafts, email_accounts, sends
from research_inter_bridge.auth import export_account_data, register
from research_inter_bridge.errors import EmailAccountError, MigrationError, SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_draft_sender import VAULT, gmail
from tests.test_drafts import professor, student

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def approved(
    connection: sqlite3.Connection,
    tmp_path: Path,
    user: int | None = None,
    faculty: int | None = None,
) -> tuple[int, int]:
    """An approved draft with a sender; returns (user_id, draft_id)."""

    faculty_id = faculty if faculty is not None else professor(connection)
    if user is None:
        user = student(connection, tmp_path)
        gmail(connection, user, f"sub-{user}")
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft.id,
        version_no=draft.current.version_no,
        require_sender=True,
    )
    return user, draft.id


def professors(connection: sqlite3.Connection, count: int) -> list[int]:
    from research_inter_bridge import faculty as fac

    return [
        professor(
            connection,
            fac.FacultyQuery(country=f"C{index}"),
            full_name=f"Prof {index}",
            profile_url=f"https://www.cs.example.edu/people/p{index}",
            email=f"p{index}@cs.example.edu",
            email_source_url=f"https://www.cs.example.edu/people/p{index}",
        )
        for index in range(count)
    ]


# --------------------------------------------------------------------------- #
# queue
# --------------------------------------------------------------------------- #


def test_queue_waits_for_the_undo_window_and_records_ids_only(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id = approved(connection, tmp_path)

    send = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)

    assert send.status == "queued"
    assert datetime.fromisoformat(send.send_after) == NOW + timedelta(seconds=60)
    row = connection.execute("SELECT * FROM email_sends").fetchone()
    assert row["message_id"].startswith("<rib.") and row["message_id"].endswith("@gmail.com>")
    assert set(row.keys()) >= {"content_sha256", "message_id"}
    assert not {"body", "subject"} & set(row.keys())
    audit = connection.execute(
        "SELECT metadata_json FROM audit_events WHERE action = 'email.send_queued'"
    ).fetchone()[0]
    assert "Dear Professor" not in audit and "jane.doe" not in audit


def test_queue_is_idempotent_per_approval(connection: sqlite3.Connection, tmp_path: Path) -> None:
    user, draft_id = approved(connection, tmp_path)

    first = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)
    again = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW + timedelta(seconds=5))

    assert again.id == first.id
    assert connection.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 1


def test_the_database_allows_one_live_send_per_approval(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id = approved(connection, tmp_path)
    send = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)
    row = dict(connection.execute("SELECT * FROM email_sends").fetchone())
    row.pop("id")
    row["message_id"] = "<other@gmail.com>"
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            f"INSERT INTO email_sends ({columns}) VALUES ({marks})", tuple(row.values())
        )

    # After an undo the same approved content can be queued again (QA point 1).
    sends.cancel(connection, user_id=user, send_id=send.id, now=NOW)
    requeued = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)
    assert requeued.id != send.id and requeued.status == "queued"


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        ("unapproved", "send_not_approved"),
        ("no_sender", "send_not_approved"),
        ("reauth", "send_reauth_needed"),
    ],
)
def test_queue_refuses_what_cannot_be_sent(
    connection: sqlite3.Connection, tmp_path: Path, setup: str, code: str
) -> None:
    user, draft_id = approved(connection, tmp_path)
    draft = drafts.get_draft(connection, user_id=user, draft_id=draft_id)
    if setup == "unapproved":
        drafts.withdraw_approval(connection, user_id=user, draft_id=draft_id)
    elif setup == "no_sender":
        # Clearing the sender makes a new version, which clears the approval.
        drafts.set_sender(connection, user_id=user, draft_id=draft_id, account_id=None)
    else:
        assert draft.current.sender_account_id is not None
        email_accounts.mark_needs_reauth(connection, account_id=draft.current.sender_account_id)

    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)

    assert excinfo.value.code == code


def test_another_students_draft_cannot_be_queued(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    _, draft_id = approved(connection, tmp_path)
    other = student(connection, tmp_path, email="ravi@example.edu")

    with pytest.raises(Exception) as excinfo:
        sends.queue(connection, user_id=other, draft_id=draft_id, now=NOW)

    assert getattr(excinfo.value, "code", None) == "draft_missing"


# --------------------------------------------------------------------------- #
# caps
# --------------------------------------------------------------------------- #


def test_the_plan_daily_cap_counts_live_sends_only(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    targets = professors(connection, 5)
    user = student(connection, tmp_path)
    gmail(connection, user, "sub-cap")
    draft_ids = [approved(connection, tmp_path, user=user, faculty=f)[1] for f in targets]
    limits = sends.Limits(plan="free", user_daily=3, global_daily=500)

    for draft_id in draft_ids[:3]:
        sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW, limits=limits)
    assert sends.allowance(connection, user_id=user, now=NOW, limits=limits) == sends.Allowance(
        plan="free", daily_cap=3, day_left=0
    )
    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=user, draft_id=draft_ids[3], now=NOW, limits=limits)
    assert excinfo.value.code == "send_limit_day"
    # Caps count on the planned UTC day: free again at midnight after NOW + 60 s.
    assert excinfo.value.retry_after == 12 * 3600 - 60 + 1

    # A cancelled send frees its slot.
    first = sends.for_draft(connection, user_id=user, draft_id=draft_ids[0])[0]
    sends.cancel(connection, user_id=user, send_id=first.id, now=NOW)
    sends.queue(connection, user_id=user, draft_id=draft_ids[3], now=NOW, limits=limits)

    # The next UTC day has a fresh allowance.
    later = NOW + timedelta(days=1, seconds=1)
    sends.queue(connection, user_id=user, draft_id=draft_ids[4], now=later, limits=limits)


def test_the_default_limits_are_the_free_plan() -> None:
    assert sends.Limits(plan="free", user_daily=20, global_daily=500) == sends.DEFAULT_LIMITS


def test_the_global_cap_applies_across_students(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = sends.Limits(global_daily=2)
    a, first = approved(connection, tmp_path)
    b_faculty = professors(connection, 2)
    sends.queue(connection, user_id=a, draft_id=first, now=NOW, limits=limits)
    b = student(connection, tmp_path, email="ravi@example.edu")
    gmail(connection, b, "sub-ravi")
    _, second = approved(connection, tmp_path, user=b, faculty=b_faculty[0])
    _, third = approved(connection, tmp_path, user=b, faculty=b_faculty[1])
    sends.queue(connection, user_id=b, draft_id=second, now=NOW, limits=limits)

    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=b, draft_id=third, now=NOW, limits=limits)

    assert excinfo.value.code == "send_limit_global"


def test_parallel_queues_cannot_pass_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = sends.Limits(user_daily=1)
    path = tmp_path / "app.db"
    with db.session(path) as connection:
        db.apply_migrations(connection)
        targets = professors(connection, 4)
        user = student(connection, tmp_path)
        gmail(connection, user, "sub-par")
        draft_ids = [approved(connection, tmp_path, user=user, faculty=f)[1] for f in targets]

    outcomes: list[str] = []
    barrier = threading.Barrier(len(draft_ids))

    def attempt(draft_id: int) -> None:
        with db.session(path) as conn:
            barrier.wait()
            try:
                sends.queue(conn, user_id=user, draft_id=draft_id, now=NOW, limits=limits)
                outcomes.append("queued")
            except SendError as exc:
                outcomes.append(exc.code)
            except sqlite3.OperationalError:
                outcomes.append("busy")

    threads = [threading.Thread(target=attempt, args=(d,)) for d in draft_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("queued") == 1
    with db.session(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 1


# --------------------------------------------------------------------------- #
# undo
# --------------------------------------------------------------------------- #


def test_undo_is_atomic_and_too_late_once_claimed(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id = approved(connection, tmp_path)
    send = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)

    cancelled = sends.cancel(connection, user_id=user, send_id=send.id, now=NOW)
    assert (cancelled.status, cancelled.error_code) == ("cancelled", "undone")

    again = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)
    connection.execute("UPDATE email_sends SET status = 'sending' WHERE id = ?", (again.id,))
    with pytest.raises(SendError) as excinfo:
        sends.cancel(connection, user_id=user, send_id=again.id, now=NOW)
    assert excinfo.value.code == "too_late"

    other = student(connection, tmp_path, email="ravi@example.edu")
    with pytest.raises(SendError) as excinfo:
        sends.cancel(connection, user_id=other, send_id=again.id, now=NOW)
    assert excinfo.value.code == "send_missing"


def test_sends_are_exported_without_text_and_deleted_with_the_account(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id = approved(connection, tmp_path)
    sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)

    exported = export_account_data(connection, user)["email_sends"]

    assert exported == [
        {
            "draft_id": draft_id,
            "version_no": 1,
            "status": "queued",
            "created_at": exported[0]["created_at"],
            "updated_at": exported[0]["updated_at"],
        }
    ]
    connection.execute("DELETE FROM users WHERE id = ?", (user,))
    assert connection.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0


# --------------------------------------------------------------------------- #
# one Gmail account per student, reconnect flag, migration guard
# --------------------------------------------------------------------------- #


def test_a_gmail_account_belongs_to_one_student(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    first = student(connection, tmp_path)
    second = student(connection, tmp_path, email="ravi@example.edu")
    gmail(connection, first, "shared-sub")

    with pytest.raises(EmailAccountError) as excinfo:
        gmail(connection, second, "shared-sub")

    assert excinfo.value.code == "email_account_taken"
    assert email_accounts.list_accounts(connection, user_id=second) == ()


def test_reconnecting_clears_the_reauth_flag(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = student(connection, tmp_path)
    account = gmail(connection, user, "sub-re")

    email_accounts.mark_needs_reauth(connection, account_id=account.id)
    assert email_accounts.get_account(connection, user_id=user, account_id=account.id).needs_reauth
    gmail(connection, user, "sub-re")

    assert not email_accounts.get_account(
        connection, user_id=user, account_id=account.id
    ).needs_reauth


def test_migration_21_stops_on_duplicate_google_accounts(tmp_path: Path) -> None:
    with db.session(tmp_path / "dup.db") as connection:
        db.apply_migrations(connection, db.MIGRATIONS[:20])
        users = [
            register(
                connection,
                email=email,
                password="correct horse battery staple",
                consents=("personal_data", "document_processing"),
            ).user_id
            for email in ("a@example.edu", "b@example.edu")
        ]
        for user_id in users:
            connection.execute(
                "INSERT INTO connected_email_accounts (user_id, provider, google_sub, email, "
                "refresh_token_enc, scopes, connected_at, updated_at) "
                "VALUES (?, 'gmail', 'same', 'x@gmail.com', ?, 's', 'now', 'now')",
                (user_id, VAULT.encrypt("t")),
            )

        with pytest.raises(MigrationError) as excinfo:
            db.apply_migrations(connection)

        assert "duplicate_google_accounts_disconnect_extra_rows_first" in str(excinfo.value)
        assert db.current_version(connection) == 20


def test_undoing_twice_says_already_undone(connection: sqlite3.Connection, tmp_path: Path) -> None:
    user, draft_id = approved(connection, tmp_path)
    send = sends.queue(connection, user_id=user, draft_id=draft_id, now=NOW)
    sends.cancel(connection, user_id=user, send_id=send.id, now=NOW)

    with pytest.raises(SendError) as excinfo:
        sends.cancel(connection, user_id=user, send_id=send.id, now=NOW)

    assert excinfo.value.code == "send_already_undone"
