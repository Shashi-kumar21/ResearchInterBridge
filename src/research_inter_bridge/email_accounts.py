"""Connected Gmail accounts and the token vault (Phase 9a, task.md §7, ADR-027).

Rules enforced here:

* **Encrypted at rest.** Only the refresh token is stored, and only as a
  Fernet token. :class:`TokenVault` wraps a ``MultiFernet``: the current key
  encrypts, and the current plus every old key decrypts, so keys can rotate
  without losing accounts (:func:`rotate_tokens`).
* **Never exposed.** :class:`ConnectedAccount` has no token field. Tokens never
  reach a log line, an audit row, an API response or the account export (which
  carries the address and connection time only).
* **Revoke first, then forget.** Disconnecting asks the provider to revoke the
  refresh token, then deletes the row even if the revoke fails. The failure is
  logged without the token; leaving a dead row would be worse.
* **Private.** Per-user rows, ``UNIQUE (user_id, google_sub)``, cascade on
  account deletion.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from . import db, notifications
from .config import Settings
from .errors import EmailAccountError

__all__ = ["EmailAccountError"]
from .logging import get_logger

logger = get_logger(__name__)

#: The opt-in read scope for reply tracking (ADR-031).
READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

#: A revoke callable gets the plain refresh token and raises on failure.
Revoker = Callable[[str], None]


class TokenVault:
    """Encrypts and decrypts tokens with the current key and any old keys."""

    __slots__ = ("_fernet",)

    def __init__(self, key: str, old_keys: tuple[str, ...] = ()) -> None:
        keys = [Fernet(key.encode("ascii"))] + [Fernet(old.encode("ascii")) for old in old_keys]
        self._fernet = MultiFernet(keys)

    def __repr__(self) -> str:  # never show key material
        return "TokenVault(<redacted>)"

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise EmailAccountError(
                "a stored token could not be decrypted with the configured keys; reconnect "
                "the account or restore the previous key in RIB_TOKEN_OLD_KEYS.",
                code="token_unreadable",
            ) from exc

    def rotate(self, token: str) -> str:
        """Re-encrypt a token under the current key."""

        return self._fernet.rotate(token.encode("ascii")).decode("ascii")


def vault_from_settings(settings: Settings) -> TokenVault:
    if not settings.gmail_enabled or not settings.token_key:
        raise EmailAccountError(
            "Gmail connection is turned off on this server.", code="gmail_disabled"
        )
    return TokenVault(settings.token_key, settings.token_old_keys)


@dataclass(frozen=True, slots=True)
class ConnectedAccount:
    """A connected account as shown to its owner. Deliberately has no token."""

    id: int
    provider: str
    email: str
    display_name: str | None
    scopes: tuple[str, ...]
    connected_at: str
    updated_at: str
    #: Google refused the stored token; the student must reconnect (ADR-028).
    needs_reauth: bool = False
    #: Reply tracking is on (ADR-031); requires the read scope.
    reply_tracking: bool = False

    @property
    def can_read(self) -> bool:
        return READ_SCOPE in self.scopes


def save_account(
    connection: sqlite3.Connection,
    vault: TokenVault,
    *,
    user_id: int,
    google_sub: str,
    email: str,
    display_name: str | None,
    refresh_token: str,
    scopes: tuple[str, ...],
    token_expires_at: str | None = None,
) -> ConnectedAccount:
    """Store or refresh one connection; the refresh token is encrypted first."""

    if not google_sub or not email or not refresh_token:
        raise EmailAccountError("google_sub, email and refresh_token are required.")
    encrypted = vault.encrypt(refresh_token)
    stamp = db.utc_now()
    with db.transaction(connection):
        # One Gmail account belongs to one student (ADR-028). The grant is not
        # revoked here: revoking it would also cut off the student who owns it.
        taken = connection.execute(
            "SELECT 1 FROM connected_email_accounts WHERE google_sub = ? AND user_id != ?",
            (google_sub, user_id),
        ).fetchone()
        if taken is not None:
            raise EmailAccountError(
                "that Gmail account is already connected to another student's account.",
                code="email_account_taken",
            )
        try:
            connection.execute(
                "INSERT INTO connected_email_accounts (user_id, provider, google_sub, email, "
                "display_name, refresh_token_enc, scopes, token_expires_at, connected_at, "
                "updated_at) "
                "VALUES (?, 'gmail', ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id, google_sub) DO UPDATE SET email = excluded.email, "
                "display_name = excluded.display_name, "
                "refresh_token_enc = excluded.refresh_token_enc, "
                "scopes = excluded.scopes, token_expires_at = excluded.token_expires_at, "
                "needs_reauth = 0, updated_at = excluded.updated_at",
                (
                    user_id,
                    google_sub,
                    email.strip().lower(),
                    display_name,
                    encrypted,
                    " ".join(sorted(set(scopes))),
                    token_expires_at,
                    stamp,
                    stamp,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # Another student connected the same Google account between the
            # check above and this insert (QA n2 on #60).
            raise EmailAccountError(
                "that Gmail account is already connected to another student's account.",
                code="email_account_taken",
            ) from exc
        row = connection.execute(
            "SELECT * FROM connected_email_accounts WHERE user_id = ? AND google_sub = ?",
            (user_id, google_sub),
        ).fetchone()
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email_account.connected",
            outcome="success",
            target_type="email_account",
            target_id=str(row["id"]),
            metadata={"provider": "gmail"},
        )
    return _row_to_account(row)


def list_accounts(connection: sqlite3.Connection, *, user_id: int) -> tuple[ConnectedAccount, ...]:
    return tuple(
        _row_to_account(row)
        for row in connection.execute(
            "SELECT * FROM connected_email_accounts WHERE user_id = ? ORDER BY connected_at, id",
            (user_id,),
        )
    )


def get_account(
    connection: sqlite3.Connection, *, user_id: int, account_id: int
) -> ConnectedAccount:
    row = _owned_row(connection, user_id, account_id)
    return _row_to_account(row)


def refresh_token(
    connection: sqlite3.Connection, vault: TokenVault, *, user_id: int, account_id: int
) -> str:
    """The decrypted refresh token, for the send path only. Never log the result."""

    return vault.decrypt(str(_owned_row(connection, user_id, account_id)["refresh_token_enc"]))


def set_reply_tracking(
    connection: sqlite3.Connection, *, user_id: int, account_id: int, enabled: bool
) -> ConnectedAccount:
    """Turn reply tracking on (needs the read scope) or off.

    Off stops all reading and deletes the history cursor. It does **not** revoke
    at Google: a revoke drops the whole grant, ``gmail.send`` included (QA B1 on
    #74). Removing the read permission entirely means disconnecting.
    """

    account = get_account(connection, user_id=user_id, account_id=account_id)
    if enabled and not account.can_read:
        raise EmailAccountError(
            "allow read access first; Google will ask once.", code="read_scope_missing"
        )
    stamp = db.utc_now()
    with db.transaction(connection):
        if enabled:
            connection.execute(
                "UPDATE connected_email_accounts SET reply_tracking = 1, "
                "read_granted_at = COALESCE(read_granted_at, ?), updated_at = ? "
                "WHERE id = ? AND user_id = ?",
                (stamp, stamp, account_id, user_id),
            )
        else:
            connection.execute(
                "UPDATE connected_email_accounts SET reply_tracking = 0, history_id = NULL, "
                "tracking_since = NULL, updated_at = ? WHERE id = ? AND user_id = ?",
                (stamp, account_id, user_id),
            )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email_account.reply_tracking",
            outcome="success",
            target_type="email_account",
            target_id=str(account_id),
            metadata={"enabled": enabled},
        )
    return get_account(connection, user_id=user_id, account_id=account_id)


def mark_needs_reauth(connection: sqlite3.Connection, *, account_id: int) -> None:
    """Flag an account whose refresh token Google refused (QA point 7 on Phase 10)."""

    with db.transaction(connection):
        changed = connection.execute(
            "UPDATE connected_email_accounts SET needs_reauth = 1, updated_at = ? "
            "WHERE id = ? AND needs_reauth = 0",
            (db.utc_now(), account_id),
        ).rowcount
        audit_id = db.record_audit_event(
            connection,
            actor="system",
            action="email_account.needs_reauth",
            outcome="success",
            target_type="email_account",
            target_id=str(account_id),
            metadata={"provider": "gmail"},
        )
        owner = connection.execute(
            "SELECT user_id FROM connected_email_accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if changed and owner is not None:
            # Once per occurrence: a later reconnect and failure notifies again.
            notifications.add(
                connection,
                user_id=int(owner[0]),
                kind="account_needs_reauth",
                target_type="email_account",
                target_id=account_id,
                event_key=f"account:{account_id}:{audit_id}",
            )


def disconnect(
    connection: sqlite3.Connection,
    vault: TokenVault,
    *,
    user_id: int,
    account_id: int,
    revoke: Revoker,
) -> None:
    """Revoke at the provider, then delete locally even if the revoke failed."""

    row = _owned_row(connection, user_id, account_id)
    _revoke_quietly(vault, row, revoke)
    with db.transaction(connection):
        connection.execute(
            "DELETE FROM connected_email_accounts WHERE id = ? AND user_id = ?",
            (account_id, user_id),
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email_account.disconnected",
            outcome="success",
            target_type="email_account",
            target_id=str(account_id),
            metadata={"provider": "gmail"},
        )


def revoke_all(
    connection: sqlite3.Connection, vault: TokenVault, *, user_id: int, revoke: Revoker
) -> int:
    """Revoke every account of a user before the account is deleted; returns the count."""

    rows = connection.execute(
        "SELECT * FROM connected_email_accounts WHERE user_id = ?", (user_id,)
    ).fetchall()
    for row in rows:
        _revoke_quietly(vault, row, revoke)
    connection.execute("DELETE FROM connected_email_accounts WHERE user_id = ?", (user_id,))
    return len(rows)


def rotate_tokens(connection: sqlite3.Connection, vault: TokenVault) -> int:
    """Re-encrypt every stored token under the current key (run after a key change)."""

    with db.transaction(connection):
        rows = connection.execute(
            "SELECT id, refresh_token_enc FROM connected_email_accounts"
        ).fetchall()
        for row in rows:
            connection.execute(
                "UPDATE connected_email_accounts SET refresh_token_enc = ? WHERE id = ?",
                (vault.rotate(str(row["refresh_token_enc"])), int(row["id"])),
            )
    return len(rows)


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, object]]:
    """Address, provider and times only: no token, ever."""

    return [
        {
            "provider": account.provider,
            "email": account.email,
            "connected_at": account.connected_at,
        }
        for account in list_accounts(connection, user_id=user_id)
    ]


def _owned_row(connection: sqlite3.Connection, user_id: int, account_id: int) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM connected_email_accounts WHERE id = ? AND user_id = ?",
        (account_id, user_id),
    ).fetchone()
    if row is None:
        raise EmailAccountError(
            f"email account {account_id} is not connected to this account.",
            code="email_account_missing",
        )
    return row


def _revoke_quietly(vault: TokenVault, row: sqlite3.Row, revoke: Revoker) -> None:
    try:
        revoke(vault.decrypt(str(row["refresh_token_enc"])))
    except Exception as exc:  # noqa: BLE001 - any provider failure must not block deletion
        logger.warning(
            "token revoke failed account=%s error=%s", int(row["id"]), type(exc).__name__
        )


def _row_to_account(row: sqlite3.Row) -> ConnectedAccount:
    return ConnectedAccount(
        id=int(row["id"]),
        provider=str(row["provider"]),
        email=str(row["email"]),
        display_name=None if row["display_name"] is None else str(row["display_name"]),
        scopes=tuple(str(row["scopes"]).split()),
        connected_at=str(row["connected_at"]),
        updated_at=str(row["updated_at"]),
        needs_reauth=bool(row["needs_reauth"]),
        reply_tracking=bool(row["reply_tracking"]),
    )
