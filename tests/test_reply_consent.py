"""Phase 11a: opt-in reply tracking consent, thread ids, reply storage (ADR-031)."""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, email_accounts, gmail_oauth, suppression
from research_inter_bridge.api import create_app
from research_inter_bridge.auth import export_account_data, register
from research_inter_bridge.errors import EmailAccountError
from tests.test_gmail_oauth import (
    CODE,
    FakeGoogle,
    begin,
    finish,
    id_token,
    settings,
)

READ = gmail_oauth.SCOPE_READ
SEND = gmail_oauth.SCOPE_SEND


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


@pytest.fixture
def user(connection: sqlite3.Connection) -> int:
    return register(
        connection,
        email="asha@example.edu",
        password="correct horse battery staple",
        consents=("personal_data", "document_processing"),
    ).user_id


def connected(connection: sqlite3.Connection, user: int, tmp_path: Path) -> int:
    """A send-only connection made through the normal flow."""

    query = begin(connection, user, tmp_path)
    return finish(connection, user, tmp_path, FakeGoogle(), state=query["state"]).id


def read_flow(
    connection: sqlite3.Connection, user: int, tmp_path: Path, account_id: int, google: FakeGoogle
):
    query = begin(connection, user, tmp_path, purpose="read", account_id=account_id)
    return query, (lambda: finish(connection, user, tmp_path, google, state=query["state"]))


def revokes(google: FakeGoogle) -> int:
    return sum(1 for url, _, _ in google.calls if url == gmail_oauth.REVOKE_URL)


def test_the_read_flow_asks_incrementally_for_read_only(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    account_id = connected(connection, user, tmp_path)

    query, _ = read_flow(connection, user, tmp_path, account_id, FakeGoogle())

    assert query["scope"].split() == ["openid", "email", SEND, READ]
    assert query["include_granted_scopes"] == "true"
    assert query["code_challenge_method"] == "S256"  # PKCE reused from 9b
    row = connection.execute("SELECT purpose, account_id FROM oauth_states").fetchone()
    assert (row[0], row[1]) == ("read", account_id)


def test_a_granted_read_scope_turns_tracking_on(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    account_id = connected(connection, user, tmp_path)
    google = FakeGoogle(
        scope=f"openid {SEND} {READ} https://www.googleapis.com/auth/userinfo.email"
    )
    _, run = read_flow(connection, user, tmp_path, account_id, google)

    account = run()

    assert account.id == account_id and account.reply_tracking and account.can_read
    stored = connection.execute(
        "SELECT read_granted_at, history_id FROM connected_email_accounts"
    ).fetchone()
    assert stored[0] is not None and stored[1] is None  # cursor set by the 11b worker


@pytest.mark.parametrize(
    ("scope", "code"),
    [
        (
            f"openid {SEND} {READ} https://www.googleapis.com/auth/gmail.modify",
            "oauth_scope_invalid",
        ),
        (f"openid {SEND}", "oauth_read_not_granted"),
    ],
)
def test_a_refused_read_grant_never_revokes_the_working_send_grant(
    connection: sqlite3.Connection, user: int, tmp_path: Path, scope: str, code: str
) -> None:
    account_id = connected(connection, user, tmp_path)
    google = FakeGoogle(scope=scope)
    _, run = read_flow(connection, user, tmp_path, account_id, google)

    with pytest.raises(EmailAccountError) as excinfo:
        run()

    assert excinfo.value.code == code
    assert revokes(google) == 0  # a revoke would drop gmail.send too (QA B1 on #74)
    assert not email_accounts.get_account(
        connection, user_id=user, account_id=account_id
    ).reply_tracking


def test_the_read_grant_must_come_back_as_the_same_google_account(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    account_id = connected(connection, user, tmp_path)
    google = FakeGoogle(scope=f"openid {SEND} {READ}", id_token=id_token(sub="someone-else"))
    _, run = read_flow(connection, user, tmp_path, account_id, google)

    with pytest.raises(EmailAccountError) as excinfo:
        run()

    assert excinfo.value.code == "oauth_wrong_account"
    assert connection.execute("SELECT COUNT(*) FROM connected_email_accounts").fetchone()[0] == 1


def test_turning_tracking_off_stops_reading_without_a_revoke(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    account_id = connected(connection, user, tmp_path)
    with pytest.raises(EmailAccountError) as excinfo:
        email_accounts.set_reply_tracking(
            connection, user_id=user, account_id=account_id, enabled=True
        )
    assert excinfo.value.code == "read_scope_missing"

    google = FakeGoogle(scope=f"openid {SEND} {READ}")
    _, run = read_flow(connection, user, tmp_path, account_id, google)
    run()
    connection.execute("UPDATE connected_email_accounts SET history_id = '12345'")

    off = email_accounts.set_reply_tracking(
        connection, user_id=user, account_id=account_id, enabled=False
    )

    assert not off.reply_tracking and off.can_read  # read access kept; only reading stopped
    assert (
        connection.execute("SELECT history_id FROM connected_email_accounts").fetchone()[0] is None
    )
    assert revokes(google) == 0


# --------------------------------------------------------------------------- #
# thread ids and storage
# --------------------------------------------------------------------------- #


def test_the_gmail_thread_id_is_stored_from_the_send_response(tmp_path: Path) -> None:
    from tests.test_gmail_send import FakeGoogle as SendGoogle
    from tests.test_send_worker import LATER, queued, run

    with db.session(tmp_path / "s.db") as connection:
        db.apply_migrations(connection)
        now = datetime.now(UTC)
        _, _, send = queued(connection, tmp_path, now)

        run(
            connection,
            tmp_path,
            now + LATER,
            SendGoogle(send=(200, {"id": "18c0ffee", "threadId": "18cthread"})),
        )

        row = connection.execute(
            "SELECT status, gmail_message_id, gmail_thread_id FROM email_sends WHERE id = ?",
            (send.id,),
        ).fetchone()
        assert tuple(row) == ("sent", "18c0ffee", "18cthread")


def test_reply_rows_are_bodiless_unique_cascading_and_exported(
    connection: sqlite3.Connection, user: int
) -> None:
    columns = {r[1] for r in connection.execute("PRAGMA table_info(email_replies)")}
    assert not columns & {"body", "snippet", "text", "html", "subject", "from_address"}
    insert = (
        "INSERT INTO email_replies (user_id, gmail_message_id, class, confidence, rules_json, "
        "evidence_json, received_at, created_at) VALUES (?, ?, 'positive', 0.9, ?, ?, 't', 't')"
    )
    connection.execute(insert, (user, "m1", json.dumps(["pos.happy_to"]), json.dumps(["happy to"])))
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(insert, (user, "m1", "[]", "[]"))

    exported = export_account_data(connection, user)["email_replies"]
    assert exported[0]["class"] == "positive" and exported[0]["evidence"] == ["happy to"]
    connection.execute("DELETE FROM users WHERE id = ?", (user,))
    assert connection.execute("SELECT COUNT(*) FROM email_replies").fetchone()[0] == 0


def test_migration_28_keeps_entries_and_adds_source_reply_and_stop(tmp_path: Path) -> None:
    with db.session(tmp_path / "m.db") as connection:
        db.apply_migrations(connection, db.MIGRATIONS[:27])
        user = register(
            connection,
            email="asha@example.edu",
            password="correct horse battery staple",
            consents=("personal_data", "document_processing"),
        ).user_id
        # A row as the version-27 schema stored it (no source or reply_id yet).
        connection.execute(
            "INSERT INTO suppressed_addresses (user_id, address, reason, created_at) "
            "VALUES (?, 'kept@example.org', 'opt_out', 't')",
            (user,),
        )

        db.apply_migrations(connection)

        row = connection.execute(
            "SELECT address, reason, source, reply_id FROM suppressed_addresses"
        ).fetchone()
        assert tuple(row) == ("kept@example.org", "opt_out", "manual", None)
        suppression.add(connection, user_id=user, address="stop@example.org", reason="stop")
        assert (
            suppression.reason_for(connection, user_id=user, address="stop@example.org") == "stop"
        )


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, FakeGoogle]]:
    google = FakeGoogle()
    monkeypatch.setattr(gmail_oauth, "http_post", google)
    with TestClient(create_app(settings(tmp_path, send_worker=False))) as client:
        client.post(
            "/api/auth/register",
            json={
                "email": "asha@example.edu",
                "password": "correct horse battery staple",
                "consents": ["personal_data", "document_processing"],
            },
        )
        url = client.post("/api/email-accounts/google/start").json()["authorization_url"]
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
        client.get(
            "/api/email-accounts/google/callback",
            params={"state": state, "code": CODE},
            follow_redirects=False,
        )
        yield client, google


def test_reply_tracking_routes(api: tuple[TestClient, FakeGoogle]) -> None:
    client, google = api
    account = client.get("/api/email-accounts").json()["accounts"][0]
    assert (account["reply_tracking"], account["read_permission"]) == (False, False)

    started = client.post(f"/api/email-accounts/{account['id']}/reply-tracking").json()
    assert started["enabled"] is False and READ in urllib.parse.unquote(
        started["authorization_url"]
    )
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(started["authorization_url"]).query)[
        "state"
    ][0]
    google.token_body["scope"] = f"openid {SEND} {READ}"
    back = client.get(
        "/api/email-accounts/google/callback",
        params={"state": state, "code": CODE},
        follow_redirects=False,
    )
    assert back.headers["location"].endswith("?gmail=tracking_on")

    account = client.get("/api/email-accounts").json()["accounts"][0]
    assert (account["reply_tracking"], account["read_permission"]) == (True, True)
    off = client.delete(f"/api/email-accounts/{account['id']}/reply-tracking").json()
    assert (off["reply_tracking"], off["read_permission"]) == (False, True)
    again = client.post(f"/api/email-accounts/{account['id']}/reply-tracking").json()
    assert again == {"enabled": True, "authorization_url": None}  # no second consent needed
    assert sum(1 for url, _, _ in google.calls if url == gmail_oauth.REVOKE_URL) == 0
