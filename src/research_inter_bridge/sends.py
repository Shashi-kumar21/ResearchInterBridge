"""The send queue: caps, idempotency and undo (Phase 10a, ADR-028).

Rules enforced here:

* **Approved content only.** A send is queued for the draft's current version
  only while its approval still matches the live content hash. The worker
  (10d) re-checks everything again at claim time and before every retry.
* **One live send per approval.** A partial unique index allows only one
  ``queued``, ``sending`` or ``sent`` row per ``(draft, content hash)``.
  Queuing again returns the existing row, so a double click or a retry never
  sends twice. A ``cancelled`` or ``failed`` send can be queued again.
* **Caps.** A per-student daily cap from the student's plan (ADR-029: Free 20,
  Established 50) and a global daily cap, passed in as :class:`Limits`. They
  are counted on the UTC calendar day of each send's planned time
  (``send_after``), so a re-queued or scheduled send counts once, on the day it
  goes out (QA point 2). They count
  ``queued``, ``sending``, ``sent`` and ``unknown`` rows (anything that may
  reach a professor). The count and the insert share one ``BEGIN IMMEDIATE``
  transaction, so parallel clicks cannot both pass a cap.
* **Undo.** A send waits :data:`UNDO_SECONDS` before the worker may claim it.
  Undo is one atomic ``UPDATE ... WHERE status = 'queued'``. If the worker got
  there first, the result is ``too_late``.
* **No text in records.** Rows and audit events hold ids, hashes and message
  ids only. The text stays in the draft history.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import db, drafts, email_accounts, followups, sendpolicy, suppression
from . import faculty as faculty_service
from .errors import EmailAccountError, SendError

UNDO_SECONDS = 60
MAX_SCHEDULE_AHEAD = timedelta(days=90)
DAY = timedelta(days=1)

#: Statuses that may reach (or may have reached) a professor; caps count these.
COUNTED_STATUSES = ("queued", "sending", "sent", "unknown", "paused")
#: Statuses covered by the one-live-send-per-approval index.
LIVE_STATUSES = ("queued", "sending", "sent", "paused")


@dataclass(frozen=True, slots=True)
class Send:
    id: int
    draft_id: int
    version_no: int
    content_sha256: str
    sender_account_id: int | None
    status: str
    send_after: str
    attempts: int
    gmail_message_id: str | None
    error_code: str | None
    created_at: str
    updated_at: str
    #: Why a due send is waiting (spacing, account_ceiling, university_cap).
    hold_reason: str | None = None


@dataclass(frozen=True, slots=True)
class Limits:
    """The caps that apply to one student (see :mod:`plans`)."""

    plan: str = "free"
    user_daily: int = 20
    global_daily: int = 500


DEFAULT_LIMITS = Limits()


@dataclass(frozen=True, slots=True)
class Allowance:
    """Sends left today, for the UI."""

    plan: str
    daily_cap: int
    day_left: int


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def message_id_for(sender_email: str) -> str:
    """A random, unique ``Message-ID``, stored before the Gmail call.

    If the process dies after Gmail accepted the message but before the row was
    updated, the id lets the student (and support) find it in Gmail's Sent
    folder (QA point 5 on Phase 10).
    """

    domain = sender_email.rsplit("@", 1)[-1].strip().lower() or "localhost"
    return f"<rib.{secrets.token_hex(16)}@{domain}>"


def queue(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    draft_id: int,
    now: datetime | None = None,
    confirm_resend: bool = False,
    limits: Limits = DEFAULT_LIMITS,
    send_at: datetime | None = None,
) -> Send:
    """Queue the approved current version; idempotent per approval.

    If an earlier send of this exact content ended ``unknown`` (it may have
    reached the professor), queuing is refused with ``send_outcome_unknown``
    unless the student confirms after checking their Sent folder
    (QA n1 on #60).
    """

    moment = now or datetime.now(UTC)
    draft = drafts.get_draft(connection, user_id=user_id, draft_id=draft_id)
    version = draft.current
    if draft.approval is None:
        raise SendError("approve this exact version before sending it.", code="send_not_approved")
    if version.sender_account_id is None:
        raise SendError(
            "choose the Gmail account to send from, then approve again.",
            code="send_sender_missing",
        )
    try:
        sender = email_accounts.get_account(
            connection, user_id=user_id, account_id=version.sender_account_id
        )
    except EmailAccountError as exc:
        raise SendError(
            "the sending account is no longer connected; choose another one.",
            code="send_sender_missing",
        ) from exc
    if sender.needs_reauth:
        raise SendError(
            f"Google asked to reconnect {sender.email}; reconnect it on the accounts page.",
            code="send_reauth_needed",
        )
    content = draft.approval.content_sha256
    suppression.require_not_suppressed(connection, user_id=user_id, address=version.recipient)
    university = None
    country = None
    try:
        member = faculty_service.get_faculty(connection, draft.target_id, now=moment)
        university = sendpolicy.normalise_university(member.institution)
        country = member.country
    except Exception:  # noqa: BLE001 - the cap is skipped, never guessed, if unknown
        university = None
    planned = moment + timedelta(seconds=UNDO_SECONDS)
    if send_at is not None:
        if send_at > moment + MAX_SCHEDULE_AHEAD:
            raise SendError(
                "a send can be scheduled at most 90 days ahead.", code="send_schedule_invalid"
            )
        # A scheduled send can be cancelled for the whole wait, not only 60 s.
        planned = max(planned, send_at)

    with db.transaction(connection):
        existing = connection.execute(
            "SELECT * FROM email_sends WHERE draft_id = ? AND content_sha256 = ? "
            "AND status IN ('queued', 'sending', 'sent', 'paused')",
            (draft_id, content),
        ).fetchone()
        if existing is not None:
            return _row_to_send(existing)
        if not confirm_resend:
            unknown = connection.execute(
                "SELECT 1 FROM email_sends WHERE draft_id = ? AND content_sha256 = ? "
                "AND status = 'unknown'",
                (draft_id, content),
            ).fetchone()
            if unknown is not None:
                raise SendError(
                    "an earlier attempt may already have reached the professor; check your "
                    "Gmail Sent folder, then confirm to send again.",
                    code="send_outcome_unknown",
                )
        if version.follow_up_of_send_id is not None:
            # Exactly one live follow-up per send, even after an edit (QA B3 on #78).
            followups.require_no_other(connection, send_id=version.follow_up_of_send_id)
        _check_caps(connection, user_id, planned, limits)
        stamp = utc_iso(moment)
        cursor = connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, "
            "sender_account_id, message_id, status, send_after, created_at, updated_at, "
            "university_key, recipient_country, follow_up_of_send_id, kind) "
            "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id,
                draft_id,
                version.version_no,
                content,
                sender.id,
                message_id_for(sender.email),
                utc_iso(planned),
                stamp,
                stamp,
                university,
                country,
                version.follow_up_of_send_id,
                "follow_up"
                if version.follow_up_of_send_id is not None
                else "response"
                if version.reply_to_reply_id is not None
                else "first",
            ),
        )
        send_id = int(cursor.lastrowid or 0)
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email.send_queued",
            outcome="success",
            target_type="email_send",
            target_id=str(send_id),
            metadata={
                "draft_id": draft_id,
                "version_no": version.version_no,
                "content_sha256": content,
                "sender_account_id": sender.id,
            },
        )
        row = connection.execute("SELECT * FROM email_sends WHERE id = ?", (send_id,)).fetchone()
    return _row_to_send(row)


def cancel(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    send_id: int,
    now: datetime | None = None,
) -> Send:
    """Undo a queued or paused send. Fails with ``too_late`` once claimed."""

    stamp = utc_iso(now or datetime.now(UTC))
    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE email_sends SET status = 'cancelled', error_code = 'undone', updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status IN ('queued', 'paused')",
            (stamp, send_id, user_id),
        )
        row = connection.execute(
            "SELECT * FROM email_sends WHERE id = ? AND user_id = ?", (send_id, user_id)
        ).fetchone()
        if row is None:
            raise SendError(f"send {send_id} was not found.", code="send_missing")
        if cursor.rowcount == 0 and row["status"] == "cancelled":
            raise SendError("this email was already undone.", code="send_already_undone")
        if cursor.rowcount == 0:
            raise SendError(
                "too late to undo: this email is already being sent or has finished.",
                code="too_late",
            )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email.send_cancelled",
            outcome="success",
            target_type="email_send",
            target_id=str(send_id),
            metadata={"draft_id": int(row["draft_id"])},
        )
    return _row_to_send(row)


def resume(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    send_id: int,
    now: datetime | None = None,
) -> Send:
    """Put a paused send back in the queue, with a fresh 60-second undo window.

    The claim-time re-check still runs, so a send whose account is still
    flagged is paused again rather than sent.
    """

    moment = now or datetime.now(UTC)
    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE email_sends SET status = 'queued', send_after = ?, error_code = NULL, "
            "hold_reason = NULL, attempts = 0, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'paused'",
            (
                utc_iso(moment + timedelta(seconds=UNDO_SECONDS)),
                utc_iso(moment),
                send_id,
                user_id,
            ),
        )
        row = connection.execute(
            "SELECT * FROM email_sends WHERE id = ? AND user_id = ?", (send_id, user_id)
        ).fetchone()
        if row is None:
            raise SendError(f"send {send_id} was not found.", code="send_missing")
        if cursor.rowcount == 0:
            raise SendError("only a paused send can be resumed.", code="send_not_paused")
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email.send_resumed",
            outcome="success",
            target_type="email_send",
            target_id=str(send_id),
            metadata={"draft_id": int(row["draft_id"])},
        )
    return _row_to_send(row)


def paused_count(connection: sqlite3.Connection, *, user_id: int, account_id: int) -> int:
    return int(
        connection.execute(
            "SELECT COUNT(*) FROM email_sends WHERE user_id = ? AND sender_account_id = ? "
            "AND status = 'paused'",
            (user_id, account_id),
        ).fetchone()[0]
    )


def resume_account(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    account_id: int,
    now: datetime | None = None,
) -> int:
    """Re-queue every paused send from one of the student's accounts (QA n2 on #67).

    Each gets a fresh 60-second undo window; spacing at claim time spreads them
    out. Refused while the account still needs reconnecting.
    """

    account = email_accounts.get_account(connection, user_id=user_id, account_id=account_id)
    if account.needs_reauth:
        raise SendError(f"reconnect {account.email} first, then resume.", code="send_reauth_needed")
    moment = now or datetime.now(UTC)
    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE email_sends SET status = 'queued', send_after = ?, error_code = NULL, "
            "hold_reason = NULL, attempts = 0, updated_at = ? "
            "WHERE user_id = ? AND sender_account_id = ? AND status = 'paused'",
            (
                utc_iso(moment + timedelta(seconds=UNDO_SECONDS)),
                utc_iso(moment),
                user_id,
                account_id,
            ),
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="email.sends_resumed",
            outcome="success",
            target_type="email_account",
            target_id=str(account_id),
            metadata={"count": cursor.rowcount},
        )
    return int(cursor.rowcount)


def get(connection: sqlite3.Connection, *, user_id: int, send_id: int) -> Send:
    row = connection.execute(
        "SELECT * FROM email_sends WHERE id = ? AND user_id = ?", (send_id, user_id)
    ).fetchone()
    if row is None:
        raise SendError(f"send {send_id} was not found.", code="send_missing")
    return _row_to_send(row)


def for_draft(connection: sqlite3.Connection, *, user_id: int, draft_id: int) -> tuple[Send, ...]:
    """A draft's sends, newest first."""

    return tuple(
        _row_to_send(row)
        for row in connection.execute(
            "SELECT * FROM email_sends WHERE user_id = ? AND draft_id = ? ORDER BY id DESC",
            (user_id, draft_id),
        )
    )


def latest_status(connection: sqlite3.Connection, *, user_id: int) -> dict[int, str]:
    """Each draft's most recent send status, in one indexed query (for list badges)."""

    return {
        int(row[0]): str(row[1])
        for row in connection.execute(
            "SELECT draft_id, status FROM email_sends WHERE id IN ("
            "SELECT MAX(id) FROM email_sends WHERE user_id = ? GROUP BY draft_id)",
            (user_id,),
        )
    }


def allowance(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    now: datetime | None = None,
    limits: Limits = DEFAULT_LIMITS,
) -> Allowance:
    moment = now or datetime.now(UTC)
    return Allowance(
        plan=limits.plan,
        daily_cap=limits.user_daily,
        day_left=max(0, limits.user_daily - _count(connection, moment, user_id)),
    )


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, object]]:
    """Ids, status and times only: no text, no message ids."""

    return [
        {
            "draft_id": int(row["draft_id"]),
            "version_no": int(row["version_no"]),
            "status": str(row["status"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }
        for row in connection.execute(
            "SELECT draft_id, version_no, status, created_at, updated_at FROM email_sends "
            "WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
    ]


def _day_bounds(moment: datetime) -> tuple[datetime, datetime]:
    start = datetime.combine(moment.astimezone(UTC).date(), datetime.min.time(), tzinfo=UTC)
    return start, start + DAY


def _count(connection: sqlite3.Connection, planned: datetime, user_id: int | None) -> int:
    """Counted sends planned on the same UTC day as ``planned``."""

    start, end = _day_bounds(planned)
    placeholders = ", ".join("?" for _ in COUNTED_STATUSES)
    where = "user_id = ? AND " if user_id is not None else ""
    params: tuple[object, ...] = ((user_id,) if user_id is not None else ()) + (
        utc_iso(start),
        utc_iso(end),
        *COUNTED_STATUSES,
    )
    sql = (
        f"SELECT COUNT(*) FROM email_sends WHERE {where}send_after >= ? "  # noqa: S608
        f"AND send_after < ? AND status IN ({placeholders})"
    )
    return int(connection.execute(sql, params).fetchone()[0])


def _check_caps(
    connection: sqlite3.Connection, user_id: int, planned: datetime, limits: Limits
) -> None:
    """Must run inside the queuing transaction (QA point 2 on Phase 10)."""

    checks = (
        (user_id, limits.user_daily, "send_limit_day", "a day on your plan"),
        (None, limits.global_daily, "send_limit_global", "a day across the service"),
    )
    for subject, cap, code, label in checks:
        if _count(connection, planned, subject) >= cap:
            _, end = _day_bounds(planned)
            raise SendError(
                f"the limit of {cap} emails {label} is reached; try again later.",
                code=code,
                retry_after=max(1, int((end - planned).total_seconds()) + 1),
            )


def _row_to_send(row: sqlite3.Row) -> Send:
    return Send(
        id=int(row["id"]),
        draft_id=int(row["draft_id"]),
        version_no=int(row["version_no"]),
        content_sha256=str(row["content_sha256"]),
        sender_account_id=None
        if row["sender_account_id"] is None
        else int(row["sender_account_id"]),
        status=str(row["status"]),
        send_after=str(row["send_after"]),
        attempts=int(row["attempts"]),
        gmail_message_id=None if row["gmail_message_id"] is None else str(row["gmail_message_id"]),
        error_code=None if row["error_code"] is None else str(row["error_code"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        hold_reason=None if row["hold_reason"] is None else str(row["hold_reason"]),
    )
