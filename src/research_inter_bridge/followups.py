"""One follow-up per email, after three recipient-local working days (Phase 11d, ADR-031).

* **When:** the start (09:00 in the professor's zone) of the working day after
  three full working days have passed since the email went out. Weekends,
  national holidays (the ``holidays`` package) and configured closures don't
  count. An out-of-office reply with a readable return date moves the
  follow-up to after that date.
* **Not when:** any reply that is not an out-of-office message (needs_review
  included, to be safe), a bounce, a rejection, a stop, a suppressed address,
  or a draft the student has changed since sending. Each of these is recorded
  with a reason. The same checks run again when the follow-up is claimed for
  sending.
* **Exactly one:** ``follow_ups.send_id`` is UNIQUE. A follow-up is never
  followed up.
* **How:** a new version of the same draft, marked with the send it follows
  up, so it needs fresh approval and goes through the normal lint, caps,
  university cap, timing advice and undo window. It is sent in the same Gmail
  thread (``threadId``, ``In-Reply-To`` and ``References``) with the subject
  "Re: <original subject>".
* **The template invents nothing.** It uses the professor's verified name,
  the date the email went out and the student's own name.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from . import db, drafts, profiles, schedule, suppression, timezones
from . import faculty as faculty_service
from .config import Settings
from .errors import ResearchInterBridgeError, SendError
from .logging import get_logger
from .replies import NOT_A_REPLY

logger = get_logger(__name__)

WORKING_DAYS = 3
MORNING = time(9, 0)


@dataclass(frozen=True, slots=True)
class Outcome:
    send_id: int
    status: str  # 'prepared', 'suppressed', 'skipped', 'not_due'
    reason: str | None = None
    draft_id: int | None = None


def _working(day: date, country_code: str | None, closures: tuple[schedule.Closure, ...]) -> bool:
    if day.weekday() >= 5:
        return False
    if schedule.holiday_name(country_code, day):
        return False
    return not any(
        c.start <= day <= c.end and (not c.country or c.country == country_code) for c in closures
    )


def _next_working_morning(
    after: date, zone: tzinfo, country_code: str | None, closures: tuple[schedule.Closure, ...]
) -> datetime:
    day = after + timedelta(days=1)
    while not _working(day, country_code, closures):
        day += timedelta(days=1)
    return datetime.combine(day, MORNING, tzinfo=zone).astimezone(UTC)


def due_at(
    sent_at: datetime,
    zone: tzinfo,
    *,
    country_code: str | None = None,
    closures: tuple[schedule.Closure, ...] = (),
    return_date: date | None = None,
) -> datetime:
    """09:00 local on the working day after three full working days since ``sent_at``."""

    day = sent_at.astimezone(zone).date()
    counted = 0
    while counted < WORKING_DAYS:
        day += timedelta(days=1)
        if _working(day, country_code, closures):
            counted += 1
    due = _next_working_morning(day, zone, country_code, closures)
    if return_date is not None:
        due = max(due, _next_working_morning(return_date, zone, country_code, closures))
    return due


def _resolve_return(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def blocking_reason(connection: sqlite3.Connection, *, user_id: int, send_id: int) -> str | None:
    """Why this email must not be followed up (also re-checked at claim time)."""

    rows = connection.execute(
        "SELECT class FROM email_replies WHERE user_id = ? AND send_id = ?", (user_id, send_id)
    ).fetchall()
    classes = {str(row[0]) for row in rows}
    for cls, reason in (("bounce", "bounced"), ("stop", "stop"), ("rejection", "rejection")):
        if cls in classes:
            return reason
    if classes - NOT_A_REPLY:
        return "reply_received"
    recipient = _original(connection, send_id)
    if recipient and suppression.reason_for(
        connection, user_id=user_id, address=recipient["recipient"]
    ):
        return "recipient_suppressed"
    return None


def _original(connection: sqlite3.Connection, send_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT s.*, v.subject, v.recipient, v.follow_up_of_send_id, d.target_id "
        "FROM email_sends AS s JOIN draft_versions AS v "
        "ON v.draft_id = s.draft_id AND v.version_no = s.version_no "
        "JOIN email_drafts AS d ON d.id = s.draft_id WHERE s.id = ?",
        (send_id,),
    ).fetchone()
    return row


def thread_headers(connection: sqlite3.Connection, send_id: int) -> tuple[str | None, str | None]:
    """(Message-ID to reply to, Gmail thread id) for a follow-up of ``send_id``."""

    row = connection.execute(
        "SELECT rfc_message_id, message_id, gmail_thread_id FROM email_sends WHERE id = ?",
        (send_id,),
    ).fetchone()
    if row is None:
        return None, None
    reply_to = row["rfc_message_id"] or row["message_id"]
    return (str(reply_to) if reply_to else None), (
        str(row["gmail_thread_id"]) if row["gmail_thread_id"] else None
    )


def _record(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    due: datetime,
    status: str,
    reason: str | None,
    version_no: int | None = None,
) -> None:
    connection.execute(
        "INSERT INTO follow_ups (user_id, send_id, draft_id, version_no, due_at, status, reason, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (send_id) DO NOTHING",
        (
            int(row["user_id"]),
            int(row["id"]),
            int(row["draft_id"]),
            version_no,
            due.isoformat(),
            status,
            reason,
            db.utc_now(),
        ),
    )


def body_for(professor: str, sent_on: date, student: str) -> str:
    when = f"{sent_on.day} {sent_on.strftime('%B')} {sent_on.year}"
    return (
        f"Dear Professor {professor},\n\n"
        f"I am writing to follow up on my email of {when} about a possible research "
        "internship in your group. I understand you are very busy, and I would be grateful "
        "for a short reply, even if the answer is no.\n\n"
        "Thank you for your time.\n\n"
        f"Best regards,\n{student}"
    )


def prepare_due(
    connection: sqlite3.Connection, settings: Settings, *, now: datetime | None = None
) -> list[Outcome]:
    """Create the follow-up draft for every email whose waiting time has passed."""

    moment = now or datetime.now(UTC)
    closures = schedule.load_closures(settings.closures_file)
    candidates = connection.execute(
        "SELECT s.*, v.subject, v.recipient, v.follow_up_of_send_id, d.target_id "
        "FROM email_sends AS s JOIN draft_versions AS v "
        "ON v.draft_id = s.draft_id AND v.version_no = s.version_no "
        "JOIN email_drafts AS d ON d.id = s.draft_id "
        "WHERE s.status = 'sent' AND s.claimed_at IS NOT NULL AND v.follow_up_of_send_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM follow_ups AS f WHERE f.send_id = s.id) "
        "ORDER BY s.id LIMIT 200"
    ).fetchall()
    outcomes: list[Outcome] = []
    for row in candidates:
        try:
            outcomes.append(_prepare_one(connection, row, moment, closures))
        except ResearchInterBridgeError as exc:
            logger.warning(
                "follow-up for send %s failed code=%s", row["id"], getattr(exc, "code", "error")
            )
    return outcomes


def _zone_for(connection: sqlite3.Connection, row: sqlite3.Row) -> tuple[tzinfo, str | None]:
    zone = timezones.zone_for(
        connection,
        user_id=int(row["user_id"]),
        university_key=row["university_key"],
        country=row["recipient_country"],
    )
    return (zone if zone is not None else UTC), timezones.country_code(row["recipient_country"])


def _prepare_one(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    moment: datetime,
    closures: tuple[schedule.Closure, ...],
) -> Outcome:
    send_id, user_id = int(row["id"]), int(row["user_id"])
    zone, country_code = _zone_for(connection, row)
    sent_at = datetime.fromisoformat(str(row["claimed_at"]))
    returns = [
        _resolve_return(r[0])
        for r in connection.execute(
            "SELECT return_date FROM email_replies WHERE send_id = ? AND class = 'out_of_office'",
            (send_id,),
        )
    ]
    latest_return = max((r for r in returns if r is not None), default=None)
    due = due_at(
        sent_at, zone, country_code=country_code, closures=closures, return_date=latest_return
    )
    if moment < due:
        return Outcome(send_id, "not_due")
    reason = blocking_reason(connection, user_id=user_id, send_id=send_id)
    with db.transaction(connection):
        if reason is None:
            newest = connection.execute(
                "SELECT MAX(version_no) FROM draft_versions WHERE draft_id = ?", (row["draft_id"],)
            ).fetchone()[0]
            if newest is not None and int(newest) != int(row["version_no"]):
                reason = "draft_changed"
                _record(connection, row, due=due, status="skipped", reason=reason)
                return Outcome(send_id, "skipped", reason)
        if reason is not None:
            _record(connection, row, due=due, status="suppressed", reason=reason)
            return Outcome(send_id, "suppressed", reason)
    try:
        member = faculty_service.get_faculty(connection, int(row["target_id"]), now=moment)
        student = profiles.load_profile(connection, user_id).full_name.strip()
    except ResearchInterBridgeError:
        with db.transaction(connection):
            _record(connection, row, due=due, status="skipped", reason="details_missing")
        return Outcome(send_id, "skipped", "details_missing")
    subject = f"Re: {row['subject']}"
    if len(subject) > 200:
        with db.transaction(connection):
            _record(connection, row, due=due, status="skipped", reason="subject_too_long")
        return Outcome(send_id, "skipped", "subject_too_long")
    draft = drafts._store(
        connection,
        user_id=user_id,
        faculty_id=int(row["target_id"]),
        source="generated",
        subject=subject,
        body=body_for(member.full_name, sent_at.astimezone(zone).date(), student),
        recipient=str(row["recipient"]) if row["recipient"] else None,
        cv_version_id=None,
        evidence=[],
        flags=[],
        sender_account_id=None
        if row["sender_account_id"] is None
        else int(row["sender_account_id"]),
        follow_up_of_send_id=send_id,
    )
    with db.transaction(connection):
        _record(
            connection,
            row,
            due=due,
            status="prepared",
            reason=None,
            version_no=draft.current.version_no,
        )
        db.record_audit_event(
            connection,
            actor="system",
            action="follow_up.prepared",
            outcome="success",
            target_type="email_draft",
            target_id=str(draft.id),
            metadata={"send_id": send_id, "version_no": draft.current.version_no},
        )
    return Outcome(send_id, "prepared", None, draft.id)


def require_still_wanted(connection: sqlite3.Connection, *, user_id: int, send_id: int) -> None:
    """Claim-time re-check for a follow-up send."""

    reason = blocking_reason(connection, user_id=user_id, send_id=send_id)
    if reason is not None:
        raise SendError(f"follow-up no longer needed ({reason}).", code="follow_up_suppressed")


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    return [
        {
            "send_id": int(row["send_id"]),
            "status": str(row["status"]),
            "reason": row["reason"],
            "due_at": str(row["due_at"]),
        }
        for row in connection.execute(
            "SELECT send_id, status, reason, due_at FROM follow_ups WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
    ]
