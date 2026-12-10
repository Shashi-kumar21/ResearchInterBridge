"""Phase 10d: the send worker, send-time re-checks and the send routes (ADR-028)."""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.policy import default
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, drafts, email_accounts, gmail_send, send_worker, sends
from research_inter_bridge.api import create_app
from research_inter_bridge.errors import SendError
from tests import test_api_drafts as api_drafts
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_drafts import professor, student
from tests.test_gmail_oauth import KEY, settings
from tests.test_gmail_send import FakeGoogle

VAULT = email_accounts.TokenVault(KEY)


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


@pytest.fixture
def now() -> datetime:
    return datetime.now(UTC)


def queued(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime, **account: object
) -> tuple[int, int, sends.Send]:
    """An approved draft with a connected sender, queued at ``now``."""

    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    values: dict[str, object] = {
        "user_id": user,
        "google_sub": "sub-1",
        "email": "asha.rao@gmail.com",
        "display_name": "Asha Rao",
        "refresh_token": "1//refresh",
        "scopes": ("https://www.googleapis.com/auth/gmail.send",),
    }
    values.update(account)
    email_accounts.save_account(connection, VAULT, **values)  # type: ignore[arg-type]
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft.id,
        version_no=draft.current.version_no,
        require_sender=True,
    )
    return user, draft.id, sends.queue(connection, user_id=user, draft_id=draft.id, now=now)


def run(connection: sqlite3.Connection, tmp_path: Path, at: datetime, google: FakeGoogle) -> int:
    return send_worker.run_once(connection, settings(tmp_path), now=at, call=google)


def status_of(connection: sqlite3.Connection, send_id: int) -> tuple[str, str | None, int]:
    row = connection.execute(
        "SELECT status, error_code, attempts FROM email_sends WHERE id = ?", (send_id,)
    ).fetchone()
    return str(row[0]), row[1], int(row[2])


LATER = timedelta(seconds=61)


# --------------------------------------------------------------------------- #
# delivery
# --------------------------------------------------------------------------- #


def test_nothing_is_sent_inside_the_undo_window_then_it_is_sent_once(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    _, draft_id, send = queued(connection, tmp_path, now)
    google = FakeGoogle()

    assert run(connection, tmp_path, now + timedelta(seconds=59), google) == 0
    assert google.calls == []

    assert run(connection, tmp_path, now + LATER, google) == 1
    assert run(connection, tmp_path, now + LATER * 2, google) == 0  # never twice

    row = connection.execute("SELECT * FROM email_sends").fetchone()
    assert (row["status"], row["gmail_message_id"], row["attempts"]) == ("sent", "18c0ffee", 1)
    raw = base64.urlsafe_b64decode(json.loads(google.calls[-1][1])["raw"])
    message = message_from_bytes(raw, policy=default)
    assert message["Message-ID"] == row["message_id"]
    assert message["From"] == "Asha Rao <asha.rao@gmail.com>"
    assert message["To"] == "jane.doe@cs.example.edu"
    attachments = list(message.iter_attachments())
    assert [a.get_content_type() for a in attachments] == ["application/pdf"]
    assert attachments[0].get_filename() == "Asha_Rao_CV.pdf"
    audit = "\n".join(
        r[0]
        for r in connection.execute(
            "SELECT metadata_json FROM audit_events WHERE action LIKE 'email.%'"
        )
    )
    assert "18c0ffee" in audit
    for text in ("Dear Professor", "jane.doe@", "1//refresh", "ya29"):
        assert text not in audit
    assert send.draft_id == draft_id


def test_the_profile_name_is_used_when_google_has_none(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    queued(connection, tmp_path, now, display_name=None)
    google = FakeGoogle()

    run(connection, tmp_path, now + LATER, google)

    raw = base64.urlsafe_b64decode(json.loads(google.calls[-1][1])["raw"])
    assert message_from_bytes(raw, policy=default)["From"] == "Asha Rao <asha.rao@gmail.com>"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("edit", "draft_changed"),
        ("withdraw", "approval_withdrawn"),
        ("disconnect", "draft_changed"),
    ],
)
def test_a_change_during_the_undo_window_cancels_the_send(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime, change: str, code: str
) -> None:
    user, draft_id, send = queued(connection, tmp_path, now)
    current = drafts.get_draft(connection, user_id=user, draft_id=draft_id).current
    if change == "edit":
        drafts.edit(connection, user_id=user, draft_id=draft_id, subject="New", body=current.body)
    elif change == "withdraw":
        drafts.withdraw_approval(connection, user_id=user, draft_id=draft_id)
    else:
        assert current.sender_account_id is not None
        email_accounts.disconnect(
            connection,
            VAULT,
            user_id=user,
            account_id=current.sender_account_id,
            revoke=lambda t: None,
        )
    google = FakeGoogle()

    run(connection, tmp_path, now + LATER, google)

    assert status_of(connection, send.id)[:2] == ("cancelled", code)
    assert google.calls == []


def test_a_flagged_account_or_unverified_recipient_cancels_at_send_time(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    user, draft_id, send = queued(connection, tmp_path, now)
    account_id = drafts.get_draft(
        connection, user_id=user, draft_id=draft_id
    ).current.sender_account_id
    assert account_id is not None
    email_accounts.mark_needs_reauth(connection, account_id=account_id)

    run(connection, tmp_path, now + LATER, FakeGoogle())

    assert status_of(connection, send.id)[:2] == ("cancelled", "send_reauth_needed")


def test_retries_back_off_recheck_each_time_and_stop_after_three_attempts(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    _, _, send = queued(connection, tmp_path, now)
    google = FakeGoogle(send=(503, {}))

    run(connection, tmp_path, now + LATER, google)
    assert status_of(connection, send.id) == ("queued", "gmail_unavailable", 1)
    assert run(connection, tmp_path, now + LATER + timedelta(seconds=29), google) == 0

    run(connection, tmp_path, now + LATER + timedelta(seconds=30), google)
    assert status_of(connection, send.id) == ("queued", "gmail_unavailable", 2)

    run(connection, tmp_path, now + LATER + timedelta(seconds=150), google)
    assert status_of(connection, send.id) == ("failed", "gmail_unavailable", 3)
    assert sum(1 for call in google.calls if call[0] == gmail_send.SEND_URL) == 3


def test_a_retry_runs_the_full_recheck_again(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    user, draft_id, send = queued(connection, tmp_path, now)
    run(connection, tmp_path, now + LATER, FakeGoogle(send=(429, {})))
    assert status_of(connection, send.id)[0] == "queued"

    drafts.withdraw_approval(connection, user_id=user, draft_id=draft_id)
    google = FakeGoogle()
    run(connection, tmp_path, now + LATER + timedelta(seconds=30), google)

    assert status_of(connection, send.id)[:2] == ("cancelled", "approval_withdrawn")
    assert google.calls == []


def test_an_unknown_outcome_is_never_retried_and_needs_confirmation_to_resend(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    user, draft_id, send = queued(connection, tmp_path, now)
    run(connection, tmp_path, now + LATER, FakeGoogle(send=gmail_send.TransportError(sent=True)))
    assert status_of(connection, send.id)[:2] == ("unknown", "gmail_outcome_unknown")
    assert run(connection, tmp_path, now + LATER * 5, FakeGoogle()) == 0

    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=user, draft_id=draft_id, now=now + LATER)
    assert excinfo.value.code == "send_outcome_unknown"

    again = sends.queue(
        connection, user_id=user, draft_id=draft_id, now=now + LATER, confirm_resend=True
    )
    assert again.status == "queued" and again.id != send.id


def test_a_reauth_failure_fails_the_send_and_flags_the_account(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    user, draft_id, send = queued(connection, tmp_path, now)

    run(connection, tmp_path, now + LATER, FakeGoogle(token=(400, {"error": "invalid_grant"})))

    assert status_of(connection, send.id)[:2] == ("failed", "gmail_reauth_needed")
    account_id = drafts.get_draft(
        connection, user_id=user, draft_id=draft_id
    ).current.sender_account_id
    assert account_id is not None
    assert email_accounts.get_account(connection, user_id=user, account_id=account_id).needs_reauth


def test_the_claim_is_atomic_and_undo_is_too_late_after_it(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    user, _, send = queued(connection, tmp_path, now)

    assert (
        send_worker.claim(connection, send.id, now=now + timedelta(seconds=10)) is None
    )  # not due
    assert send_worker.claim(connection, send.id, now=now + LATER) is not None
    assert send_worker.claim(connection, send.id, now=now + LATER) is None

    with pytest.raises(SendError) as excinfo:
        sends.cancel(connection, user_id=user, send_id=send.id)
    assert excinfo.value.code == "too_late"


def test_a_row_stuck_in_sending_becomes_unknown(
    connection: sqlite3.Connection, tmp_path: Path, now: datetime
) -> None:
    _, _, send = queued(connection, tmp_path, now)
    send_worker.claim(connection, send.id, now=now + LATER)

    assert send_worker.recover_stale(connection, now=now + LATER + timedelta(minutes=4)) == 0
    assert send_worker.recover_stale(connection, now=now + LATER + timedelta(minutes=6)) == 1
    assert status_of(connection, send.id)[:2] == ("unknown", "interrupted")


def test_the_idle_poll_uses_the_partial_due_index(connection: sqlite3.Connection) -> None:
    plan = connection.execute(
        "EXPLAIN QUERY PLAN SELECT id FROM email_sends WHERE status = 'queued' "
        "AND send_after <= ? ORDER BY send_after LIMIT 10",
        ("2026-01-01",),
    ).fetchall()

    assert any("idx_email_sends_due" in str(tuple(row)) for row in plan)


# --------------------------------------------------------------------------- #
# lifespan worker
# --------------------------------------------------------------------------- #


def test_the_worker_runs_in_the_lifespan_and_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks: list[int] = []
    monkeypatch.setattr(send_worker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(send_worker, "run_once", lambda *a, **k: ticks.append(1) or 0)

    started = time.monotonic()
    with TestClient(create_app(settings(tmp_path))):
        deadline = time.monotonic() + 5
        while not ticks and time.monotonic() < deadline:
            time.sleep(0.01)
    assert ticks
    assert time.monotonic() - started < 10


def test_no_worker_runs_when_gmail_is_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticks: list[int] = []
    monkeypatch.setattr(send_worker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(send_worker, "run_once", lambda *a, **k: ticks.append(1) or 0)

    with TestClient(create_app(settings(tmp_path, gmail_enabled=False, token_key=None))):
        time.sleep(0.1)

    assert ticks == []


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def api(tmp_path: Path) -> Iterator[tuple[TestClient, int]]:
    config = settings(tmp_path, send_worker=False)
    professor_id = api_drafts.seed_professor(config)
    with TestClient(create_app(config)) as client:
        api_drafts.student(client)
        with db.session(config.database_path) as connection:
            user = connection.execute("SELECT id FROM users").fetchone()[0]
            email_accounts.save_account(
                connection,
                VAULT,
                user_id=user,
                google_sub="sub-1",
                email="asha.rao@gmail.com",
                display_name="Asha Rao",
                refresh_token="1//refresh",
                scopes=("https://www.googleapis.com/auth/gmail.send",),
            )
        draft = api_drafts.new_draft(client, professor_id)
        approved = client.post(f"/api/drafts/{draft['id']}/approve", json={"version_no": 1})
        assert approved.status_code == 200, approved.text
        yield client, draft["id"]


def test_send_list_and_undo_routes(api: tuple[TestClient, int]) -> None:
    client, draft_id = api

    queued_send = client.post(f"/api/drafts/{draft_id}/send", json={})
    assert queued_send.status_code == 202, queued_send.text
    body = queued_send.json()
    assert body["status"] == "queued" and "message_id" not in body and "body" not in body
    again = client.post(f"/api/drafts/{draft_id}/send", json={})
    assert again.json()["id"] == body["id"]

    listing = client.get(f"/api/drafts/{draft_id}/sends").json()
    assert [s["id"] for s in listing["sends"]] == [body["id"]]
    assert listing["allowance"] == {"plan": "free", "daily_cap": 20, "day_left": 19}

    undone = client.delete(f"/api/sends/{body['id']}")
    assert undone.status_code == 200 and undone.json()["status"] == "cancelled"
    twice = client.delete(f"/api/sends/{body['id']}")
    assert twice.status_code == 409 and twice.json()["error"]["code"] == "send_already_undone"


def test_send_routes_are_private(api: tuple[TestClient, int]) -> None:
    client, draft_id = api
    send_id = client.post(f"/api/drafts/{draft_id}/send", json={}).json()["id"]
    client.post("/api/auth/logout")
    api_drafts.student(client, email="ravi@example.edu")

    assert client.post(f"/api/drafts/{draft_id}/send", json={}).status_code == 404
    assert client.get(f"/api/drafts/{draft_id}/sends").status_code == 404
    assert client.delete(f"/api/sends/{send_id}").status_code == 404
    client.cookies.clear()
    assert client.post(f"/api/drafts/{draft_id}/send", json={}).status_code == 401


def test_the_send_cap_returns_429_with_retry_after(
    api: tuple[TestClient, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, draft_id = api
    with db.session(Path(client.app.state.settings.database_path)) as connection:  # type: ignore[attr-defined]
        for index in range(20):
            connection.execute(
                "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, "
                "message_id, status, send_after, created_at, updated_at) "
                "VALUES (1, ?, 1, ?, ?, 'sent', ?, ?, ?)",
                (draft_id, f"h{index}", f"<m{index}@x>", *(sends.utc_iso(datetime.now(UTC)),) * 3),
            )

    refused = client.post(f"/api/drafts/{draft_id}/send", json={})

    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "send_limit_day"
    assert int(refused.headers["Retry-After"]) >= 1


def test_send_is_refused_when_gmail_is_off(tmp_path: Path) -> None:
    config = settings(tmp_path, gmail_enabled=False, token_key=None)
    with TestClient(create_app(config)) as client:
        api_drafts.student(client)
        refused = client.post("/api/drafts/1/send", json={})

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "gmail_disabled"


def test_each_claim_reads_the_clock_again(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QA n1 on #63: later rows in a batch get a fresh stamp, not the batch start."""

    start = datetime.now(UTC)
    _, _, send = queued(connection, tmp_path, start - LATER)
    stamps = iter([start, start + timedelta(minutes=3), start + timedelta(minutes=3)])

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return next(stamps)

    monkeypatch.setattr(send_worker, "datetime", Clock)
    send_worker.run_once(connection, settings(tmp_path), call=FakeGoogle())

    row = connection.execute(
        "SELECT updated_at FROM email_sends WHERE id = ?", (send.id,)
    ).fetchone()
    assert datetime.fromisoformat(row[0]) == start + timedelta(minutes=3)


def test_the_draft_list_carries_the_latest_send_status(api: tuple[TestClient, int]) -> None:
    client, draft_id = api
    assert client.get("/api/drafts").json()["drafts"][0]["send_status"] is None

    send_id = client.post(f"/api/drafts/{draft_id}/send", json={}).json()["id"]
    assert client.get("/api/drafts").json()["drafts"][0]["send_status"] == "queued"
    client.delete(f"/api/sends/{send_id}")
    assert client.get("/api/drafts").json()["drafts"][0]["send_status"] == "cancelled"
