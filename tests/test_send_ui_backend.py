"""Phase 10j backend: warm-up usage, resume all, removing one's own opt-out."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, email_accounts, sendpolicy, sends, suppression
from research_inter_bridge.errors import EmailAccountError, SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_drafts import student
from tests.test_gmail_send import FakeGoogle
from tests.test_guardrails import history
from tests.test_send_worker import LATER, api, queued, run  # noqa: F401

PROF = "jane.doe@cs.example.edu"


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def test_account_usage_shows_the_warmup_step(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    user, _, send = queued(connection, tmp_path, now)
    assert send.sender_account_id is not None

    fresh = sendpolicy.account_usage(
        connection, account_id=send.sender_account_id, plan_cap=20, now=now
    )
    assert (fresh.warmup_day, fresh.ceiling, fresh.sent_last_24h) == (1, 5, 0)

    days = [now - timedelta(days=d, hours=1) for d in range(1, 4)] + [now - timedelta(hours=2)]
    history(connection, send, user=user, claimed=days)
    later = sendpolicy.account_usage(
        connection, account_id=send.sender_account_id, plan_cap=20, now=now
    )
    assert (later.warmup_day, later.ceiling, later.sent_last_24h) == (4, 12, 1)

    many = [now - timedelta(days=d, hours=1) for d in range(4, 12)]
    history(connection, send, user=user, claimed=many, offset=50)
    done = sendpolicy.account_usage(
        connection, account_id=send.sender_account_id, plan_cap=20, now=now
    )
    assert (done.warmup_day, done.ceiling) == (None, 20)


def test_resume_all_requeues_every_paused_send_once_reconnected(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    user, _, send = queued(connection, tmp_path, now)
    run(connection, tmp_path, now + LATER, FakeGoogle(token=(400, {"error": "invalid_grant"})))
    account_id = send.sender_account_id
    assert account_id is not None
    assert sends.paused_count(connection, user_id=user, account_id=account_id) == 1

    with pytest.raises(SendError) as excinfo:
        sends.resume_account(connection, user_id=user, account_id=account_id)
    assert excinfo.value.code == "send_reauth_needed"

    from tests.test_send_worker import VAULT

    email_accounts.save_account(
        connection,
        VAULT,
        user_id=user,
        google_sub="sub-1",
        email="asha.rao@gmail.com",
        display_name="Asha Rao",
        refresh_token="1//fresh",
        scopes=("https://www.googleapis.com/auth/gmail.send",),
    )
    assert sends.resume_account(connection, user_id=user, account_id=account_id, now=now) == 1
    assert sends.paused_count(connection, user_id=user, account_id=account_id) == 0
    other = student(connection, tmp_path, email="ravi@example.edu")
    with pytest.raises(EmailAccountError) as missing:
        sends.resume_account(connection, user_id=other, account_id=account_id)
    assert missing.value.code == "email_account_missing"


def test_only_ones_own_manual_opt_out_can_be_removed(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = student(connection, tmp_path)
    suppression.add(connection, user_id=user, address=PROF)
    suppression.add(connection, user_id=user, address="no@example.org", reason="not_interested")

    suppression.remove_opt_out(connection, user_id=user, address="JANE.doe@cs.example.edu")

    assert suppression.reason_for(connection, user_id=user, address=PROF) is None
    with pytest.raises(SendError) as excinfo:
        suppression.remove_opt_out(connection, user_id=user, address="no@example.org")
    assert excinfo.value.code == "suppression_permanent"
    with pytest.raises(SendError) as excinfo:
        suppression.remove_opt_out(connection, user_id=user, address=PROF)
    assert excinfo.value.code == "suppression_missing"
    suppression.add_global(connection, address="b@example.org", reason="hard_bounce")
    with pytest.raises(SendError):
        suppression.remove_opt_out(connection, user_id=user, address="b@example.org")
    audit = "\n".join(
        r[0]
        for r in connection.execute(
            "SELECT metadata_json FROM audit_events WHERE action = 'suppression.removed'"
        )
    )
    assert suppression.digest(PROF) in audit and PROF not in audit


def test_ui_backend_routes(api: tuple[TestClient, int]) -> None:  # noqa: F811
    client, _ = api

    account = client.get("/api/email-accounts").json()["accounts"][0]
    assert (account["warmup_day"], account["daily_ceiling"], account["paused_sends"]) == (1, 5, 0)
    assert client.post(f"/api/email-accounts/{account['id']}/resume").json() == {"resumed": 0}

    client.post("/api/suppressions", json={"address": "x@example.org"})
    removed = client.post("/api/suppressions/remove", json={"address": "x@example.org"})
    assert removed.status_code == 200 and removed.json()["entries"] == []
    assert (
        client.post("/api/suppressions/remove", json={"address": "x@example.org"}).status_code
        == 404
    )
