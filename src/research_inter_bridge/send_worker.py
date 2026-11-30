"""Deliver queued sends: claim, re-check, send (Phase 10d, ADR-028).

Rules enforced here:

* **Atomic claim.** A due row is claimed with
  ``UPDATE ... SET status = 'sending' WHERE id = ? AND status = 'queued'``.
  Exactly one worker wins, even with several processes on one database.
* **Full re-check on every attempt.** Before each Gmail call (the first and
  every retry), :func:`recheck` confirms all of the following:

  * the draft's current version is still the queued one, with the same live
    hash (otherwise ``draft_changed``);
  * the approval still matches (otherwise ``approval_withdrawn``);
  * the recipient is still the professor's verified address;
  * the sender is still the student's, connected and not flagged;
  * there is a display name (the Google name, else the profile name);
  * lint has no blocking finding.

  A failed check cancels the send with that code.
* **Retries.** Only ``gmail_rate_limited`` and ``gmail_unavailable`` are
  retried, at most :data:`MAX_ATTEMPTS` attempts with backoff. A retry puts
  the row back to ``queued`` with a later ``send_after``, so the next claim
  runs the full re-check again (QA point 6).
* **Never resend blindly.** ``gmail_outcome_unknown``, an unexpected error
  after the message was handed to Gmail, or a row left in ``sending`` longer
  than :data:`STALE_AFTER` (a crash) all become ``unknown``, never ``failed``
  (QA point 5).
* **No text in records.** Rows and audit events hold ids, hashes and Gmail's
  message id only.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import cv, cvpdf, db, drafts, email_accounts, gmail_send, lint, mime, profiles
from . import faculty as faculty_service
from .config import Settings
from .errors import ResearchInterBridgeError, SendError
from .logging import get_logger
from .sends import utc_iso as _iso

logger = get_logger(__name__)

MAX_ATTEMPTS = 3
#: Delay before attempt 2 and attempt 3.
BACKOFF = (timedelta(seconds=30), timedelta(seconds=120))
#: Longer than one attempt can take (10 s token + 30 s send + rendering).
STALE_AFTER = timedelta(minutes=5)
POLL_SECONDS = 5.0
#: Sweep for stale rows every this many polls (about once a minute).
RECOVER_EVERY = 12
BATCH = 10


@dataclass(frozen=True, slots=True)
class Prepared:
    raw: bytes
    account_id: int


def recover_stale(connection: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Mark rows stuck in ``sending`` (a crash mid-send) as ``unknown``."""

    moment = now or datetime.now(UTC)
    with db.transaction(connection):
        rows = connection.execute(
            "SELECT id, user_id FROM email_sends WHERE status = 'sending' AND updated_at < ?",
            (_iso(moment - STALE_AFTER),),
        ).fetchall()
        for row in rows:
            connection.execute(
                "UPDATE email_sends SET status = 'unknown', error_code = 'interrupted', "
                "updated_at = ? WHERE id = ? AND status = 'sending'",
                (_iso(moment), int(row["id"])),
            )
            _audit(connection, int(row["user_id"]), int(row["id"]), "email.send_unknown", {})
    if rows:
        logger.warning("recovered %s interrupted sends as unknown", len(rows))
    return len(rows)


def due_ids(connection: sqlite3.Connection, *, now: datetime) -> list[int]:
    """The idle poll: one query on the partial ``idx_email_sends_due`` index."""

    return [
        int(row[0])
        for row in connection.execute(
            "SELECT id FROM email_sends WHERE status = 'queued' AND send_after <= ? "
            "ORDER BY send_after LIMIT ?",
            (_iso(now), BATCH),
        )
    ]


def claim(connection: sqlite3.Connection, send_id: int, *, now: datetime) -> sqlite3.Row | None:
    """Claim one due row; ``None`` if another worker (or an undo) got there first."""

    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE email_sends SET status = 'sending', attempts = attempts + 1, updated_at = ? "
            "WHERE id = ? AND status = 'queued' AND send_after <= ?",
            (_iso(now), send_id, _iso(now)),
        )
        if cursor.rowcount == 0:
            return None
        row: sqlite3.Row = connection.execute(
            "SELECT * FROM email_sends WHERE id = ?", (send_id,)
        ).fetchone()
        return row


def recheck(connection: sqlite3.Connection, row: sqlite3.Row, *, now: datetime) -> Prepared:
    """Every send-time rule; raises :class:`SendError` with the cancel code."""

    user_id = int(row["user_id"])
    try:
        draft = drafts.get_draft(connection, user_id=user_id, draft_id=int(row["draft_id"]))
    except ResearchInterBridgeError as exc:
        raise SendError("the draft no longer exists.", code="draft_changed") from exc
    version = draft.current
    if version.version_no != int(row["version_no"]) or drafts.live_content_hash(version) != str(
        row["content_sha256"]
    ):
        raise SendError("the draft changed after Send was clicked.", code="draft_changed")
    if draft.approval is None or draft.approval.content_sha256 != str(row["content_sha256"]):
        raise SendError("the approval was withdrawn.", code="approval_withdrawn")
    member = faculty_service.get_faculty(connection, draft.target_id, now=now)
    verified = faculty_service.public_email(member) if member.contact_sendable else None
    if version.recipient is None or verified != version.recipient:
        raise SendError(
            "the professor's email is no longer verified.", code="draft_recipient_unverified"
        )
    if version.sender_account_id is None or row["sender_account_id"] is None:
        raise SendError("the sending account was disconnected.", code="send_sender_missing")
    try:
        account = email_accounts.get_account(
            connection, user_id=user_id, account_id=version.sender_account_id
        )
    except ResearchInterBridgeError as exc:
        raise SendError(
            "the sending account was disconnected.", code="send_sender_missing"
        ) from exc
    if account.needs_reauth:
        raise SendError("the sending account must be reconnected.", code="send_reauth_needed")
    profile_name = ""
    with suppress(ResearchInterBridgeError):
        profile_name = profiles.load_profile(connection, user_id).full_name.strip()
    # The From name: Google's display name, else the student's profile name.
    name = (account.display_name or "").strip() or profile_name
    if not name:
        raise SendError(
            "add your name to your profile; emails need a sender name.",
            code="sender_name_missing",
        )
    blocked = lint.blocking(
        drafts.lint_draft(connection, user_id=user_id, draft_id=draft.id, require_sender=True)
    )
    if blocked:
        raise SendError("a deliverability check now blocks this email.", code="draft_lint_blocked")
    attachment = None
    if version.cv_version_id is not None:
        cv_version = cv.get_version(connection, user_id=user_id, version_id=version.cv_version_id)
        attachment = mime.Attachment(
            filename=f"{profile_name or name} CV.pdf", content=cvpdf.render(cv_version.sections)
        )
    raw = mime.build(
        from_name=name,
        from_address=account.email,
        to_address=version.recipient,
        subject=version.subject,
        body=version.body,
        message_id=str(row["message_id"]),
        date=now,
        attachment=attachment,
    )
    return Prepared(raw=raw, account_id=account.id)


def deliver(
    connection: sqlite3.Connection,
    settings: Settings,
    row: sqlite3.Row,
    *,
    now: datetime | None = None,
    call: gmail_send.HttpCall | None = None,
) -> str:
    """Re-check and send one claimed row; returns its final status."""

    moment = now or datetime.now(UTC)
    send_id, user_id = int(row["id"]), int(row["user_id"])
    handed_over = False
    try:
        prepared = recheck(connection, row, now=moment)
        vault = email_accounts.vault_from_settings(settings)
        handed_over = True
        gmail_id = gmail_send.send(
            connection,
            vault,
            settings,
            user_id=user_id,
            account_id=prepared.account_id,
            raw=prepared.raw,
            call=call,
        )
    except gmail_send.GmailError as exc:
        if exc.code == "gmail_outcome_unknown":
            return _finish(connection, row, "unknown", exc.code, moment)
        if exc.retryable and int(row["attempts"]) < MAX_ATTEMPTS:
            return _retry(connection, row, exc.code, moment)
        return _finish(connection, row, "failed", exc.code, moment)
    except SendError as exc:
        # A send-time rule failed before anything reached Gmail.
        status = "failed" if exc.code.startswith(("mime_", "cv_pdf_")) else "cancelled"
        return _finish(connection, row, status, exc.code, moment)
    except Exception:  # noqa: BLE001 - one bad row must not stop the worker
        logger.exception("send %s failed unexpectedly", send_id)
        status = "unknown" if handed_over else "failed"
        return _finish(connection, row, status, "internal_error", moment)
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_sends SET status = 'sent', gmail_message_id = ?, error_code = NULL, "
            "updated_at = ? WHERE id = ? AND status = 'sending'",
            (gmail_id, _iso(moment), send_id),
        )
        _audit(
            connection,
            user_id,
            send_id,
            "email.sent",
            {
                "draft_id": int(row["draft_id"]),
                "version_no": int(row["version_no"]),
                "content_sha256": str(row["content_sha256"]),
                "gmail_message_id": gmail_id,
            },
        )
    return "sent"


def _retry(connection: sqlite3.Connection, row: sqlite3.Row, code: str, moment: datetime) -> str:
    delay = BACKOFF[min(int(row["attempts"]), len(BACKOFF)) - 1]
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_sends SET status = 'queued', send_after = ?, error_code = ?, "
            "updated_at = ? WHERE id = ? AND status = 'sending'",
            (_iso(moment + delay), code, _iso(moment), int(row["id"])),
        )
    return "queued"


def _finish(
    connection: sqlite3.Connection, row: sqlite3.Row, status: str, code: str, moment: datetime
) -> str:
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_sends SET status = ?, error_code = ?, updated_at = ? "
            "WHERE id = ? AND status = 'sending'",
            (status, code, _iso(moment), int(row["id"])),
        )
        _audit(
            connection,
            int(row["user_id"]),
            int(row["id"]),
            f"email.send_{status}",
            {"draft_id": int(row["draft_id"]), "error_code": code},
        )
    return status


def _audit(
    connection: sqlite3.Connection,
    user_id: int,
    send_id: int,
    action: str,
    metadata: dict[str, object],
) -> None:
    db.record_audit_event(
        connection,
        actor="system",
        action=action,
        outcome="success",
        target_type="email_send",
        target_id=str(send_id),
        metadata={"user_id": user_id, **metadata},
    )


def run_once(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    now: datetime | None = None,
    call: gmail_send.HttpCall | None = None,
) -> int:
    """Claim and deliver every due row; returns how many were claimed.

    The clock is read again for each claim and each delivery (QA n1 on #63):
    a stale stamp on a row that is really sending could let another process's
    :func:`recover_stale` mark it ``unknown``, and would skew the Date header.
    ``now`` pins the clock for tests.
    """

    def clock() -> datetime:
        return now or datetime.now(UTC)

    claimed = 0
    for send_id in due_ids(connection, now=clock()):
        row = claim(connection, send_id, now=clock())
        if row is None:
            continue
        claimed += 1
        deliver(connection, settings, row, now=clock(), call=call)
    return claimed


async def run_forever(settings: Settings, stop: asyncio.Event) -> None:
    """The lifespan task: poll every few seconds until ``stop`` is set."""

    def tick(recover: bool) -> None:
        with db.session(settings.database_path) as connection:
            if recover:
                recover_stale(connection)
            run_once(connection, settings)

    polls = 0
    while not stop.is_set():
        try:
            await asyncio.to_thread(tick, polls % RECOVER_EVERY == 0)
        except Exception:  # noqa: BLE001 - keep polling; the error is logged
            logger.exception("send worker tick failed")
        polls += 1
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
