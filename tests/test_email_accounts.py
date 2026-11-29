"""Phase 9a: token vault and connected Gmail accounts (ADR-027)."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from research_inter_bridge import db, email_accounts, profiles
from research_inter_bridge.auth import export_account_data, register
from research_inter_bridge.config import Settings, load_settings
from research_inter_bridge.errors import ConfigError, EmailAccountError

KEY = Fernet.generate_key().decode()
OLD_KEY = Fernet.generate_key().decode()
GOOGLE = {
    "RIB_GOOGLE_CLIENT_ID": "client-id.apps.googleusercontent.com",
    "RIB_GOOGLE_CLIENT_SECRET": "client-secret",
    "RIB_GOOGLE_REDIRECT_URIS": "http://localhost:8000/api/email-accounts/google/callback",
}
REFRESH = "1//refresh-token-very-secret"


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


def connect(
    connection: sqlite3.Connection, vault: email_accounts.TokenVault, user: int, **overrides: object
):
    values: dict[str, object] = {
        "user_id": user,
        "google_sub": "1234567890",
        "email": "Asha.Rao@gmail.com",
        "display_name": "Asha Rao",
        "refresh_token": REFRESH,
        "scopes": ("https://www.googleapis.com/auth/gmail.send",),
    }
    values.update(overrides)
    return email_accounts.save_account(connection, vault, **values)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #


def test_gmail_is_off_by_default_and_needs_a_valid_key_when_on() -> None:
    assert load_settings({}).gmail_enabled is False
    with pytest.raises(ConfigError, match="RIB_TOKEN_KEY is\\s+not set"):
        load_settings({**GOOGLE, "RIB_GMAIL_ENABLED": "true"})
    with pytest.raises(ConfigError, match="RIB_TOKEN_KEY is not a valid key"):
        load_settings({**GOOGLE, "RIB_GMAIL_ENABLED": "true", "RIB_TOKEN_KEY": "not-a-key"})
    with pytest.raises(ConfigError, match="RIB_TOKEN_OLD_KEYS is not a valid key"):
        load_settings(
            {
                **GOOGLE,
                "RIB_GMAIL_ENABLED": "true",
                "RIB_TOKEN_KEY": KEY,
                "RIB_TOKEN_OLD_KEYS": "bad",
            }
        )
    assert load_settings(
        {**GOOGLE, "RIB_GMAIL_ENABLED": "true", "RIB_TOKEN_KEY": KEY}
    ).gmail_enabled


def test_keys_never_appear_in_repr_or_error_messages() -> None:
    settings = load_settings(
        {**GOOGLE, "RIB_GMAIL_ENABLED": "true", "RIB_TOKEN_KEY": KEY, "RIB_TOKEN_OLD_KEYS": OLD_KEY}
    )
    vault = email_accounts.vault_from_settings(settings)

    assert KEY not in repr(settings) and OLD_KEY not in repr(settings)
    assert KEY not in repr(vault)
    with pytest.raises(ConfigError) as excinfo:
        load_settings({**GOOGLE, "RIB_GMAIL_ENABLED": "true", "RIB_TOKEN_KEY": "x" + KEY[1:-2]})
    assert KEY[1:-2] not in str(excinfo.value)


def test_the_vault_is_unavailable_when_gmail_is_off(tmp_path: Path) -> None:
    with pytest.raises(EmailAccountError) as excinfo:
        email_accounts.vault_from_settings(Settings(database_path=tmp_path / "a.db"))
    assert excinfo.value.code == "gmail_disabled"


# --------------------------------------------------------------------------- #
# vault
# --------------------------------------------------------------------------- #


def test_tokens_are_encrypted_at_rest_and_round_trip(
    connection: sqlite3.Connection, user: int
) -> None:
    vault = email_accounts.TokenVault(KEY)
    account = connect(connection, vault, user)

    stored = connection.execute(
        "SELECT refresh_token_enc FROM connected_email_accounts"
    ).fetchone()[0]
    assert REFRESH not in stored
    assert (
        email_accounts.refresh_token(connection, vault, user_id=user, account_id=account.id)
        == REFRESH
    )
    assert not hasattr(account, "refresh_token")


def test_keys_rotate_without_losing_accounts(connection: sqlite3.Connection, user: int) -> None:
    old = email_accounts.TokenVault(OLD_KEY)
    account = connect(connection, old, user)
    new = email_accounts.TokenVault(KEY, (OLD_KEY,))

    assert (
        email_accounts.refresh_token(connection, new, user_id=user, account_id=account.id)
        == REFRESH
    )
    assert email_accounts.rotate_tokens(connection, new) == 1
    only_new = email_accounts.TokenVault(KEY)
    assert (
        email_accounts.refresh_token(connection, only_new, user_id=user, account_id=account.id)
        == REFRESH
    )


def test_an_unknown_key_gives_a_stable_error(connection: sqlite3.Connection, user: int) -> None:
    account = connect(connection, email_accounts.TokenVault(OLD_KEY), user)

    with pytest.raises(EmailAccountError) as excinfo:
        email_accounts.refresh_token(
            connection, email_accounts.TokenVault(KEY), user_id=user, account_id=account.id
        )
    assert excinfo.value.code == "token_unreadable"


# --------------------------------------------------------------------------- #
# accounts
# --------------------------------------------------------------------------- #


def test_several_accounts_are_allowed_and_reconnecting_updates_in_place(
    connection: sqlite3.Connection, user: int
) -> None:
    vault = email_accounts.TokenVault(KEY)
    first = connect(connection, vault, user)
    connect(connection, vault, user, google_sub="999", email="asha@uni.edu", refresh_token="other")
    again = connect(connection, vault, user, refresh_token="1//new-token")

    accounts = email_accounts.list_accounts(connection, user_id=user)
    assert [a.email for a in accounts] == ["asha.rao@gmail.com", "asha@uni.edu"]
    assert again.id == first.id
    assert (
        email_accounts.refresh_token(connection, vault, user_id=user, account_id=first.id)
        == "1//new-token"
    )


def test_disconnect_revokes_first_and_deletes_even_if_revoke_fails(
    connection: sqlite3.Connection, user: int, caplog: pytest.LogCaptureFixture
) -> None:
    vault = email_accounts.TokenVault(KEY)
    good = connect(connection, vault, user)
    bad = connect(
        connection, vault, user, google_sub="999", email="b@gmail.com", refresh_token="tok-b"
    )
    revoked: list[str] = []

    email_accounts.disconnect(
        connection, vault, user_id=user, account_id=good.id, revoke=revoked.append
    )

    def failing(token: str) -> None:
        raise OSError("network down")

    caplog.set_level(logging.DEBUG)
    email_accounts.disconnect(connection, vault, user_id=user, account_id=bad.id, revoke=failing)

    assert revoked == [REFRESH]
    assert email_accounts.list_accounts(connection, user_id=user) == ()
    assert "token revoke failed" in caplog.text
    assert "tok-b" not in caplog.text and REFRESH not in caplog.text


def test_accounts_are_private(connection: sqlite3.Connection, user: int) -> None:
    vault = email_accounts.TokenVault(KEY)
    account = connect(connection, vault, user)
    other = register(
        connection,
        email="ben@example.edu",
        password="correct horse battery staple",
        consents=("personal_data", "document_processing"),
    ).user_id

    assert email_accounts.list_accounts(connection, user_id=other) == ()
    with pytest.raises(EmailAccountError) as excinfo:
        email_accounts.refresh_token(connection, vault, user_id=other, account_id=account.id)
    assert excinfo.value.code == "email_account_missing"
    with pytest.raises(EmailAccountError):
        email_accounts.disconnect(
            connection, vault, user_id=other, account_id=account.id, revoke=lambda t: None
        )


def test_revoke_all_runs_before_deletion_and_rows_cascade(
    connection: sqlite3.Connection, user: int
) -> None:
    vault = email_accounts.TokenVault(KEY)
    connect(connection, vault, user)
    connect(connection, vault, user, google_sub="999", email="b@gmail.com", refresh_token="tok-b")
    revoked: list[str] = []

    assert email_accounts.revoke_all(connection, vault, user_id=user, revoke=revoked.append) == 2
    assert sorted(revoked) == sorted([REFRESH, "tok-b"])
    connect(connection, vault, user)
    profiles.delete_user(connection, user, actor="test")
    assert connection.execute("SELECT COUNT(*) FROM connected_email_accounts").fetchone()[0] == 0


def test_no_token_reaches_the_export_or_the_audit(
    connection: sqlite3.Connection, user: int
) -> None:
    vault = email_accounts.TokenVault(KEY)
    connect(connection, vault, user)

    exported = export_account_data(connection, user)["email_accounts"]
    assert exported == [
        {
            "provider": "gmail",
            "email": "asha.rao@gmail.com",
            "connected_at": exported[0]["connected_at"],
        }
    ]
    serialised = json.dumps(export_account_data(connection, user))
    stored = connection.execute(
        "SELECT refresh_token_enc FROM connected_email_accounts"
    ).fetchone()[0]
    assert REFRESH not in serialised and stored not in serialised
    audits = " ".join(
        row[0]
        for row in connection.execute(
            "SELECT metadata_json FROM audit_events WHERE action LIKE 'email_account.%'"
        )
    )
    assert REFRESH not in audits and stored not in audits
