"""Phase 12d: immediate account deletion with bounded waits (ADR-033)."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import account_deletion, auth, db, email_accounts
from research_inter_bridge.api import create_app
from tests.test_gmail_oauth import settings as gmail_settings

PASSWORD = "correct horse battery staple"


def _setup(connection: sqlite3.Connection, config, accounts: int = 2) -> int:  # noqa: ANN001
    user = auth.register(
        connection,
        email="asha@example.edu",
        password=PASSWORD,
        consents=("personal_data", "document_processing"),
    ).user_id
    vault = email_accounts.vault_from_settings(config)
    for n in range(accounts):
        email_accounts.save_account(
            connection,
            vault,
            user_id=user,
            google_sub=f"sub-{n}",
            email=f"asha{n}@gmail.com",
            display_name=None,
            refresh_token=f"refresh-{n}",
            scopes=("openid",),
        )
    return user


def _send(connection: sqlite3.Connection, user: int, status: str, n: int) -> None:
    connection.execute(
        "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
        "VALUES (?, 'faculty', ?, 't', 't')",
        (user, n),
    )
    draft = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
    connection.execute(
        "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
        "status, send_after, created_at, updated_at) VALUES (?, ?, 1, 'h', ?, ?, 't', 't', 't')",
        (user, draft, f"<m{n}@x>", status),
    )


@pytest.fixture
def config(tmp_path: Path):
    return gmail_settings(tmp_path)


@pytest.fixture
def connection(config):  # noqa: ANN001
    with db.session(config.database_path) as conn:
        db.apply_migrations(conn)
        yield conn


def test_revokes_run_concurrently_and_report_each_account(connection, config) -> None:  # noqa: ANN001
    user = _setup(connection, config, accounts=3)
    seen: list[str] = []
    lock = threading.Lock()

    def revoke(token: str) -> None:
        time.sleep(0.3)
        with lock:
            seen.append(token)
        if token == "refresh-1":
            raise OSError("revoke returned HTTP 500")

    started = time.monotonic()
    outcome = account_deletion.delete(
        connection,
        config,
        user_id=user,
        password=PASSWORD,
        data_directory=config.data_directory,
        revoke=revoke,
    )

    assert time.monotonic() - started < 0.8  # three 0.3 s calls, not in sequence
    assert [(a.email, a.result) for a in outcome.accounts] == [
        ("asha0@gmail.com", "revoked"),
        ("asha1@gmail.com", "failed"),
        ("asha2@gmail.com", "revoked"),
    ]
    assert sorted(seen) == ["refresh-0", "refresh-1", "refresh-2"]
    assert connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM connected_email_accounts").fetchone()[0] == 0


def test_a_hanging_revoke_times_out_and_deletion_still_happens(
    connection,
    config,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
) -> None:
    user = _setup(connection, config, accounts=2)
    monkeypatch.setattr(account_deletion, "REVOKE_CAP_SECONDS", 0.2)
    release = threading.Event()

    def revoke(token: str) -> None:
        if token == "refresh-0":
            release.wait(5)

    started = time.monotonic()
    outcome = account_deletion.delete(
        connection,
        config,
        user_id=user,
        password=PASSWORD,
        data_directory=config.data_directory,
        revoke=revoke,
    )
    elapsed = time.monotonic() - started
    release.set()

    assert elapsed < 1.5
    assert [a.result for a in outcome.accounts] == ["timeout", "revoked"]
    assert connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0


def test_queued_sends_are_cancelled_and_a_sending_one_gets_a_bounded_wait(
    connection,
    config,  # noqa: ANN001
) -> None:
    user = _setup(connection, config, accounts=0)
    _send(connection, user, "queued", 1)
    _send(connection, user, "paused", 2)
    _send(connection, user, "sending", 3)
    now = [0.0]
    naps: list[float] = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        now[0] += seconds

    cancelled_seen: list[int] = []

    def peek(conn: sqlite3.Connection, uid: int, **kw: object) -> bool:
        cancelled_seen.append(
            conn.execute("SELECT COUNT(*) FROM email_sends WHERE status = 'cancelled'").fetchone()[
                0
            ]
        )
        return original(conn, uid, **kw)  # type: ignore[arg-type]

    original = account_deletion._wait_for_sending
    account_deletion._wait_for_sending = peek  # type: ignore[assignment]
    try:
        outcome = account_deletion.delete(
            connection,
            config,
            user_id=user,
            password=PASSWORD,
            data_directory=config.data_directory,
            revoke=lambda token: None,
            clock=lambda: now[0],
            sleep=sleep,
        )
    finally:
        account_deletion._wait_for_sending = original  # type: ignore[assignment]

    assert cancelled_seen == [2]  # queued and paused cancelled before the wait
    assert outcome.cancelled_sends == 2 and outcome.send_in_flight is True
    assert now[0] >= account_deletion.SENDING_WAIT_SECONDS  # polled up to the bound
    assert set(naps) == {account_deletion.POLL_SECONDS}
    assert len(naps) <= account_deletion.SENDING_WAIT_SECONDS / account_deletion.POLL_SECONDS + 1
    assert connection.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0


def test_a_send_that_finishes_ends_the_wait_early(connection, config) -> None:  # noqa: ANN001
    user = _setup(connection, config, accounts=0)
    _send(connection, user, "sending", 1)
    polls = [0]

    def sleep(_: float) -> None:
        polls[0] += 1
        if polls[0] == 3:
            connection.execute("UPDATE email_sends SET status = 'sent' WHERE status = 'sending'")

    outcome = account_deletion.delete(
        connection,
        config,
        user_id=user,
        password=PASSWORD,
        data_directory=config.data_directory,
        revoke=lambda token: None,
        clock=lambda: 0.0,
        sleep=sleep,
    )

    assert polls[0] == 3 and outcome.send_in_flight is False


def test_a_wrong_password_changes_nothing(connection, config) -> None:  # noqa: ANN001
    user = _setup(connection, config, accounts=1)
    _send(connection, user, "queued", 1)
    calls: list[str] = []

    with pytest.raises(auth.AuthError):
        account_deletion.delete(
            connection,
            config,
            user_id=user,
            password="not the password",
            data_directory=config.data_directory,
            revoke=calls.append,
        )

    assert calls == []
    assert connection.execute("SELECT status FROM email_sends").fetchone()[0] == "queued"
    assert connection.execute("SELECT COUNT(*) FROM connected_email_accounts").fetchone()[0] == 1


def test_sending_turned_off_reports_not_attempted(tmp_path: Path) -> None:
    config = gmail_settings(tmp_path)
    with db.session(config.database_path) as connection:
        db.apply_migrations(connection)
        user = _setup(connection, config, accounts=1)
        off = gmail_settings(tmp_path, gmail_enabled=False)
        outcome = account_deletion.delete(
            connection,
            off,
            user_id=user,
            password=PASSWORD,
            data_directory=off.data_directory,
            revoke=lambda token: pytest.fail("must not call Google"),
        )
    assert [a.result for a in outcome.accounts] == ["not_attempted"]


def test_the_route_needs_delete_typed_and_limits_password_tries(tmp_path: Path) -> None:
    config = gmail_settings(tmp_path)
    with TestClient(create_app(config)) as client:
        client.post(
            "/api/auth/register",
            json={
                "email": "asha@example.edu",
                "password": PASSWORD,
                "consents": ["personal_data", "document_processing"],
            },
        )
        assert (
            client.request("DELETE", "/api/auth/account", json={"password": PASSWORD}).status_code
            == 422
        )
        codes = [
            client.request(
                "DELETE",
                "/api/auth/account",
                json={"password": "wrong password!", "confirm": "DELETE"},
            ).status_code
            for _ in range(6)
        ]
        assert codes[:5] == [403] * 5 and codes[5] == 429
        assert client.get("/api/auth/me").status_code == 200


def test_the_worker_finishing_after_deletion_does_not_fail(connection, config) -> None:  # noqa: ANN001
    from datetime import UTC, datetime

    from research_inter_bridge import send_worker

    user = _setup(connection, config, accounts=0)
    _send(connection, user, "sending", 1)
    row = connection.execute("SELECT * FROM email_sends").fetchone()
    account_deletion.delete(
        connection,
        config,
        user_id=user,
        password=PASSWORD,
        data_directory=config.data_directory,
        revoke=lambda token: None,
        clock=iter([0.0, 99.0, 99.0]).__next__,
        sleep=lambda _: None,
    )

    assert send_worker._finish(connection, row, "failed", "x", datetime.now(UTC)) == "failed"
    assert connection.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
