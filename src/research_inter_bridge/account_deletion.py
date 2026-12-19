"""Immediate account deletion (Phase 12d, ADR-033, QA B2 on #82).

After the password is re-checked (by :func:`auth.delete_account`):

1. Queued and paused sends are cancelled, so the worker claims nothing new.
2. A send already ``sending`` gets a bounded wait: the row is polled every
   :data:`POLL_SECONDS` for up to :data:`SENDING_WAIT_SECONDS`. If it is still
   sending, deletion goes ahead and the result says one email may have gone.
3. Every connected Gmail account is revoked at Google **concurrently**, each
   call with its own timeout and the whole step capped at
   :data:`REVOKE_CAP_SECONDS`. A failure or timeout never blocks deletion; the
   result says, per account, whether access was removed.
4. The cascade deletes everything else.

The whole request is therefore bounded: at most 30 s of waiting plus 10 s of
revoking.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from . import auth, email_accounts, gmail_oauth
from .config import Settings
from .logging import get_logger

logger = get_logger(__name__)

SENDING_WAIT_SECONDS = 30.0
POLL_SECONDS = 0.25
REVOKE_CAP_SECONDS = 10.0
#: Google's page where a student can remove the app's access themselves.
GOOGLE_PERMISSIONS_URL = "https://myaccount.google.com/connections"


@dataclass(frozen=True)
class AccountRevoke:
    email: str
    #: 'revoked', 'failed', 'timeout' or 'not_attempted' (sending turned off).
    result: str


@dataclass
class Deletion:
    accounts: list[AccountRevoke] = field(default_factory=list)
    #: True when an email was still being sent when the account was deleted.
    send_in_flight: bool = False
    cancelled_sends: int = 0


def _wait_for_sending(
    connection: sqlite3.Connection,
    user_id: int,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> bool:
    """Poll for a send in flight; True if one is still sending at the deadline."""

    deadline = clock() + SENDING_WAIT_SECONDS
    while True:
        busy = connection.execute(
            "SELECT 1 FROM email_sends WHERE user_id = ? AND status = 'sending' LIMIT 1",
            (user_id,),
        ).fetchone()
        if busy is None:
            return False
        if clock() >= deadline:
            return True
        sleep(POLL_SECONDS)


def _revoke_all(
    connection: sqlite3.Connection,
    settings: Settings,
    user_id: int,
    revoke: Callable[[str], None],
) -> list[AccountRevoke]:
    rows = connection.execute(
        "SELECT id, email, refresh_token_enc FROM connected_email_accounts WHERE user_id = ? "
        "ORDER BY id",
        (user_id,),
    ).fetchall()
    if not rows:
        return []
    if not settings.gmail_enabled:
        return [AccountRevoke(str(r["email"]), "not_attempted") for r in rows]
    vault = email_accounts.vault_from_settings(settings)
    tokens: list[tuple[str, str | None]] = []
    for row in rows:  # decrypt here: threads only make the network call
        try:
            tokens.append((str(row["email"]), vault.decrypt(str(row["refresh_token_enc"]))))
        except Exception:  # noqa: BLE001 - an unreadable token cannot be revoked
            tokens.append((str(row["email"]), None))
    pool = ThreadPoolExecutor(max_workers=min(8, len(tokens)), thread_name_prefix="revoke")
    futures = {
        index: pool.submit(revoke, token)
        for index, (_, token) in enumerate(tokens)
        if token is not None
    }
    wait(list(futures.values()), timeout=REVOKE_CAP_SECONDS)
    pool.shutdown(wait=False, cancel_futures=True)  # never wait past the cap
    results: list[AccountRevoke] = []
    for index, (email, _) in enumerate(tokens):
        future = futures.get(index)
        if future is None:
            outcome = "failed"
        elif not future.done():
            outcome = "timeout"
        elif future.exception() is not None:
            outcome = "failed"
        else:
            outcome = "revoked"
        if outcome != "revoked":
            logger.warning("revoke on account deletion: %s", outcome)
        results.append(AccountRevoke(email, outcome))
    return results


def delete(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    password: str,
    data_directory: Path | str,
    revoke: Callable[[str], None] = gmail_oauth.revoke,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Deletion:
    outcome = Deletion()

    def before(conn: sqlite3.Connection, uid: int) -> None:
        cursor = conn.execute(
            "UPDATE email_sends SET status = 'cancelled', error_code = 'account_deleted' "
            "WHERE user_id = ? AND status IN ('queued', 'paused')",
            (uid,),
        )
        outcome.cancelled_sends = int(cursor.rowcount)
        outcome.send_in_flight = _wait_for_sending(conn, uid, clock=clock, sleep=sleep)
        outcome.accounts = _revoke_all(conn, settings, uid, revoke)
        conn.execute("DELETE FROM connected_email_accounts WHERE user_id = ?", (uid,))

    auth.delete_account(
        connection,
        user_id=user_id,
        password=password,
        data_directory=data_directory,
        before_delete=before,
    )
    return outcome
