"""One follow-up per professor, after three recipient-local working days (Phase 11d, ADR-031).

* **When:** 09:00 in the professor's zone on the working day after three full
  working days have passed since the email went out. Weekends, national
  holidays and closures don't count; closures are matched by country and
  university. An out-of-office reply's return date (at most
  :data:`MAX_RETURN_AHEAD` ahead) moves it later.
* **Only if we can know there was no reply (QA B1 on #78).** The sending
  account must have reply tracking on, be healthy, have been checked fully
  within :data:`FRESH_CHECK`, and have tracked since before the email went
  out, because a new history cursor never reads earlier mail. Without that, no
  follow-up is offered. The same rule is checked again at claim time.
* **Not too old (QA B2):** a follow-up is not offered :data:`MAX_AGE` after
  the email went out. An out-of-office return date extends that.
* **Not when:** any reply on any email to that professor that isn't an
  out-of-office message (needs_review included, to be safe), a bounce, a
  rejection, a stop, a suppressed address, a draft changed since sending, or
  a follow-up already prepared or sent to that professor.
* **Exactly one:** ``follow_ups.send_id`` is UNIQUE. Queuing and claiming
  refuse a second live follow-up of the same send (QA B3).
* **How:** a new version of the same draft (fresh approval, the full send
  path), prepared in one transaction (QA n5). It goes in the same Gmail
  thread only when sent from the same account (QA B6).
* **The template invents nothing:** the salutation and signature use the same
  rules as the first email (QA B5), plus the date it went out.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from . import db, drafts, notifications, profiles, schedule, suppression, timezones
from . import faculty as faculty_service
from .config import Settings
from .errors import ResearchInterBridgeError, SendError
from .logging import get_logger
from .replies import NOT_A_REPLY

logger = get_logger(__name__)

WORKING_DAYS = 3
MORNING = time(9, 0)
#: How recent the last full reply check must be (cadence is 15 minutes).
FRESH_CHECK = timedelta(hours=1)
#: No follow-up after this long, unless an out-of-office return date says otherwise.
MAX_AGE = timedelta(days=30)
#: Return dates further ahead than this are ignored (QA B4).
MAX_RETURN_AHEAD = timedelta(days=180)
#: Grace after a stated return date.
AFTER_RETURN = timedelta(days=14)
#: Candidate page size, and pages per run (QA R3 on #78).
PAGE = 200
MAX_PAGES = 10
#: Live send statuses that count as "the follow-up exists".
LIVE = ("queued", "sending", "sent", "paused", "unknown")


@dataclass(frozen=True, slots=True)
class Outcome:
    send_id: int
    status: str  # 'prepared', 'suppressed', 'skipped', 'not_due', 'waiting'
    reason: str | None = None
    draft_id: int | None = None


def _working(
    day: date,
    country_code: str | None,
    university: str | None,
    closures: tuple[schedule.Closure, ...],
) -> bool:
    if day.weekday() >= 5 or schedule.holiday_name(country_code, day):
        return False
    # Reuse the scheduler's closure matching (country and university; QA n1).
    return schedule._closure(day, country_code, university, closures) is None


def _next_working_morning(
    after: date,
    zone: tzinfo,
    country_code: str | None,
    university: str | None,
    closures: tuple[schedule.Closure, ...],
) -> datetime:
    day = after + timedelta(days=1)
    for _ in range(400):
        if _working(day, country_code, university, closures):
            break
        day += timedelta(days=1)
    return datetime.combine(day, MORNING, tzinfo=zone).astimezone(UTC)


def due_at(
    sent_at: datetime,
    zone: tzinfo,
    *,
    country_code: str | None = None,
    university: str | None = None,
    closures: tuple[schedule.Closure, ...] = (),
    return_date: date | None = None,
) -> datetime:
    """09:00 local on the working day after three full working days since ``sent_at``."""

    day = sent_at.astimezone(zone).date()
    counted = 0
    for _ in range(400):
        if counted >= WORKING_DAYS:
            break
        day += timedelta(days=1)
        if _working(day, country_code, university, closures):
            counted += 1
    due = _next_working_morning(day, zone, country_code, university, closures)
    if return_date is not None:
        due = max(due, _next_working_morning(return_date, zone, country_code, university, closures))
    return due


def _sane_return(value: str | None, sent_at: datetime) -> date | None:
    """A stored return date, ignored when absurd (QA B4: 'back on 9999-12-31')."""

    if not value:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    if parsed < sent_at.date() or parsed > (sent_at + MAX_RETURN_AHEAD).date():
        return None
    return parsed


def blocking_reason(connection: sqlite3.Connection, *, user_id: int, send_id: int) -> str | None:
    """Why this professor must not be followed up (QA n2: across all their emails)."""

    row = connection.execute(
        "SELECT draft_id FROM email_sends WHERE id = ? AND user_id = ?", (send_id, user_id)
    ).fetchone()
    if row is None:
        return "send_missing"
    draft_id = int(row[0])
    classes = {
        str(r[0])
        for r in connection.execute(
            "SELECT r.class FROM email_replies AS r JOIN email_sends AS s ON s.id = r.send_id "
            "WHERE r.user_id = ? AND s.draft_id = ?",
            (user_id, draft_id),
        )
    }
    for cls, reason in (("bounce", "bounced"), ("stop", "stop"), ("rejection", "rejection")):
        if cls in classes:
            return reason
    if classes - NOT_A_REPLY:
        return "reply_received"
    original = _original(connection, send_id)
    if (
        original is not None
        and original["recipient"]
        and suppression.reason_for(connection, user_id=user_id, address=original["recipient"])
    ):
        return "recipient_suppressed"
    return None


def coverage_reason(connection: sqlite3.Connection, *, send_id: int, now: datetime) -> str | None:
    """None when reply tracking has covered this email up to now (QA B1 on #78).

    'not_tracked' can never become covered (tracking started after the email went
    out); 'check_stale' may resolve once the next check succeeds.
    """

    row = connection.execute(
        "SELECT s.claimed_at, a.reply_tracking, a.needs_reauth, a.tracking_since, a.reply_ok_at "
        "FROM email_sends AS s LEFT JOIN connected_email_accounts AS a "
        "ON a.id = s.sender_account_id WHERE s.id = ?",
        (send_id,),
    ).fetchone()
    if row is None or row["reply_tracking"] is None or not row["reply_tracking"]:
        return "not_tracked"
    if row["tracking_since"] is None or row["claimed_at"] is None:
        return "not_tracked"
    if str(row["tracking_since"]) > str(row["claimed_at"]):
        return "not_tracked"  # replies before tracking started were never read
    if row["needs_reauth"] or row["reply_ok_at"] is None:
        return "check_stale"
    if datetime.fromisoformat(str(row["reply_ok_at"])) < now - FRESH_CHECK:
        return "check_stale"
    return None


def _original(connection: sqlite3.Connection, send_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT s.*, v.subject, v.recipient, v.follow_up_of_send_id AS version_follow_up, "
        "d.target_id FROM email_sends AS s JOIN draft_versions AS v "
        "ON v.draft_id = s.draft_id AND v.version_no = s.version_no "
        "JOIN email_drafts AS d ON d.id = s.draft_id WHERE s.id = ?",
        (send_id,),
    ).fetchone()
    return row


def thread_headers(
    connection: sqlite3.Connection, send_id: int, account_id: int | None
) -> tuple[str | None, str | None]:
    """(Message-ID to reply to, Gmail thread id). The thread id is per mailbox, so it is
    used only when the follow-up goes from the original account (QA B6 on #78)."""

    row = connection.execute(
        "SELECT rfc_message_id, message_id, gmail_thread_id, sender_account_id FROM email_sends "
        "WHERE id = ?",
        (send_id,),
    ).fetchone()
    if row is None:
        return None, None
    reply_to = row["rfc_message_id"] or row["message_id"]
    same_mailbox = account_id is not None and row["sender_account_id"] == account_id
    thread = str(row["gmail_thread_id"]) if row["gmail_thread_id"] and same_mailbox else None
    return (str(reply_to) if reply_to else None), thread


def body_for(salutation: str, sent_on: date, student: str) -> str:
    when = f"{sent_on.day} {sent_on.strftime('%B')} {sent_on.year}"
    return (
        f"{salutation}\n\n"
        f"I am writing to follow up on my email of {when} about a possible research "
        "internship in your group. I understand you are very busy, and I would be grateful "
        "for a short reply, even if the answer is no.\n\n"
        "Thank you for your time.\n\n"
        f"Best regards,\n{student}"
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
    cursor = connection.execute(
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
    if cursor.rowcount and status == "prepared":
        notifications.add(
            connection,
            user_id=int(row["user_id"]),
            kind="follow_up_ready",
            target_type="email_draft",
            target_id=int(row["draft_id"]),
            event_key=f"send:{int(row['id'])}",
        )


def prepare_due(
    connection: sqlite3.Connection, settings: Settings, *, now: datetime | None = None
) -> list[Outcome]:
    """Create the follow-up draft for every email whose waiting time has passed."""

    moment = now or datetime.now(UTC)
    closures = schedule.load_closures(settings.closures_file)
    # Indexed by claimed_at (QA n6): at least 3 days old, at most MAX_AGE plus the
    # longest return-date extension, so old history is never scanned.
    oldest = moment - MAX_RETURN_AHEAD - AFTER_RETURN
    newest = (moment - timedelta(days=WORKING_DAYS)).isoformat()
    fresh_since = (moment - FRESH_CHECK).isoformat()
    outcomes: list[Outcome] = []
    cursor = (oldest.isoformat(), 0)
    # Page through the window by (claimed_at, id) so rows that keep waiting or
    # failing never hold the slots of due ones (QA R3 on #78).
    for _ in range(MAX_PAGES):
        candidates = connection.execute(
            "SELECT s.*, v.subject, v.recipient, d.target_id FROM email_sends AS s "
            "JOIN draft_versions AS v ON v.draft_id = s.draft_id AND v.version_no = s.version_no "
            "JOIN email_drafts AS d ON d.id = s.draft_id "
            "LEFT JOIN connected_email_accounts AS a ON a.id = s.sender_account_id "
            "WHERE s.claimed_at IS NOT NULL "
            "AND (s.claimed_at > ? OR (s.claimed_at = ? AND s.id > ?)) "
            "AND s.claimed_at <= ? AND s.status = 'sent' AND s.follow_up_of_send_id IS NULL "
            "AND v.follow_up_of_send_id IS NULL AND v.reply_to_reply_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM follow_ups AS f WHERE f.send_id = s.id) "
            # A stale account would only 'wait': leave it out. Untracked rows still
            # come through, to be recorded once.
            "AND (a.id IS NULL OR a.reply_tracking = 0 OR a.tracking_since IS NULL "
            "OR a.tracking_since > s.claimed_at "
            "OR (a.needs_reauth = 0 AND a.reply_ok_at >= ?)) "
            "ORDER BY s.claimed_at, s.id LIMIT ?",
            (cursor[0], cursor[0], cursor[1], newest, fresh_since, PAGE),
        ).fetchall()
        for row in candidates:
            try:
                outcomes.append(_prepare_one(connection, row, moment, closures))
            except Exception:  # noqa: BLE001 - one bad row must not stop the others (QA B4)
                logger.exception("follow-up for send %s failed", row["id"])
        if len(candidates) < PAGE:
            break
        cursor = (str(candidates[-1]["claimed_at"]), int(candidates[-1]["id"]))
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
    university = row["university_key"]
    sent_at = datetime.fromisoformat(str(row["claimed_at"]))
    returns = [
        _sane_return(r[0], sent_at)
        for r in connection.execute(
            "SELECT return_date FROM email_replies WHERE send_id = ? AND class = 'out_of_office'",
            (send_id,),
        )
    ]
    latest_return = max((r for r in returns if r is not None), default=None)
    due = due_at(
        sent_at,
        zone,
        country_code=country_code,
        university=university,
        closures=closures,
        return_date=latest_return,
    )
    if moment < due:
        return Outcome(send_id, "not_due")
    limit = sent_at + MAX_AGE
    if latest_return is not None:
        limit = max(limit, datetime.combine(latest_return, MORNING, tzinfo=zone) + AFTER_RETURN)
    if moment > limit:
        with db.transaction(connection):
            _record(connection, row, due=due, status="skipped", reason="too_old")
        return Outcome(send_id, "skipped", "too_old")
    coverage = coverage_reason(connection, send_id=send_id, now=moment)
    if coverage == "not_tracked":
        with db.transaction(connection):
            _record(connection, row, due=due, status="skipped", reason="not_tracked")
        return Outcome(send_id, "skipped", "not_tracked")
    if coverage == "check_stale":
        return Outcome(send_id, "waiting", "check_stale")  # try again after the next check

    try:
        member = faculty_service.get_faculty(connection, int(row["target_id"]), now=moment)
        profile = profiles.load_profile(connection, user_id)
    except ResearchInterBridgeError:
        with db.transaction(connection):
            _record(connection, row, due=due, status="skipped", reason="details_missing")
        return Outcome(send_id, "skipped", "details_missing")
    subject = f"Re: {row['subject']}"

    # One transaction for the checks, the new version and the record (QA n5).
    with db.transaction(connection):
        reason = blocking_reason(connection, user_id=user_id, send_id=send_id)
        if reason is not None:
            _record(connection, row, due=due, status="suppressed", reason=reason)
            return Outcome(send_id, "suppressed", reason)
        newest = connection.execute(
            "SELECT MAX(version_no) FROM draft_versions WHERE draft_id = ?", (row["draft_id"],)
        ).fetchone()[0]
        if newest is not None and int(newest) != int(row["version_no"]):
            _record(connection, row, due=due, status="skipped", reason="draft_changed")
            return Outcome(send_id, "skipped", "draft_changed")
        already = connection.execute(
            "SELECT 1 FROM follow_ups AS f JOIN email_sends AS s ON s.id = f.send_id "
            "WHERE s.draft_id = ? AND f.status = 'prepared'",
            (row["draft_id"],),
        ).fetchone()
        if already is not None:  # one follow-up per professor (QA n2)
            _record(connection, row, due=due, status="skipped", reason="already_followed_up")
            return Outcome(send_id, "skipped", "already_followed_up")
        if len(subject) > 200:
            _record(connection, row, due=due, status="skipped", reason="subject_too_long")
            return Outcome(send_id, "skipped", "subject_too_long")
        draft = drafts._store(
            connection,
            user_id=user_id,
            faculty_id=int(row["target_id"]),
            source="generated",
            subject=subject,
            body=body_for(
                drafts.salutation_for(member),
                sent_at.astimezone(zone).date(),
                drafts.signature_name(profile),
            ),
            recipient=str(row["recipient"]) if row["recipient"] else None,
            cv_version_id=None,
            evidence=[],
            flags=[],
            sender_account_id=None
            if row["sender_account_id"] is None
            else int(row["sender_account_id"]),
            follow_up_of_send_id=send_id,
            own_transaction=False,
        )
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


def require_still_wanted(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    send_id: int,
    now: datetime | None = None,
    exclude_send_id: int | None = None,
) -> None:
    """Queue- and claim-time checks for a follow-up of ``send_id``."""

    reason = blocking_reason(connection, user_id=user_id, send_id=send_id)
    if reason is not None:
        raise SendError(f"follow-up no longer needed ({reason}).", code="follow_up_suppressed")
    skipped = connection.execute(
        "SELECT 1 FROM follow_ups WHERE send_id = ? AND status <> 'prepared'", (send_id,)
    ).fetchone()
    if skipped is not None:
        raise SendError("you skipped this follow-up.", code="follow_up_skipped")
    if coverage_reason(connection, send_id=send_id, now=now or datetime.now(UTC)) is not None:
        raise SendError(
            "replies could not be checked recently, so the follow-up was not sent.",
            code="follow_up_unverified",
        )
    require_no_other(connection, send_id=send_id, exclude_send_id=exclude_send_id)


def require_no_other(
    connection: sqlite3.Connection, *, send_id: int, exclude_send_id: int | None = None
) -> None:
    """Exactly one live follow-up of a send, at queue and at claim (QA B3 on #78).

    A follow-up the student skipped is refused too (QA k1 on #78).
    """

    skipped = connection.execute(
        "SELECT 1 FROM follow_ups WHERE send_id = ? AND status = 'skipped'", (send_id,)
    ).fetchone()
    if skipped is not None:
        raise SendError("you skipped this follow-up.", code="follow_up_skipped")
    marks = ", ".join("?" for _ in LIVE)
    other = connection.execute(
        f"SELECT status FROM email_sends WHERE follow_up_of_send_id = ? "  # noqa: S608
        f"AND status IN ({marks}) AND id IS NOT ? LIMIT 1",
        (send_id, *LIVE, exclude_send_id),
    ).fetchone()
    if other is not None:
        message = (
            "a follow-up to this email may already have been sent; check your Gmail Sent folder."
            if other[0] == "unknown"
            else "a follow-up to this email has already been sent."
        )
        raise SendError(message, code="follow_up_already_sent")


def skip(connection: sqlite3.Connection, *, user_id: int, draft_id: int) -> None:
    """The student declines the prepared follow-up (QA n4); the badge goes away."""

    with db.transaction(connection):
        prepared = [
            int(r[0])
            for r in connection.execute(
                "SELECT send_id FROM follow_ups WHERE user_id = ? AND draft_id = ? "
                "AND status = 'prepared'",
                (user_id, draft_id),
            )
        ]
        if not prepared:
            raise SendError("there is no prepared follow-up to skip.", code="follow_up_missing")
        marks = ", ".join("?" for _ in prepared)
        gone = connection.execute(
            f"SELECT 1 FROM email_sends WHERE follow_up_of_send_id IN ({marks}) "  # noqa: S608
            "AND status IN ('sending', 'sent', 'unknown') LIMIT 1",
            prepared,
        ).fetchone()
        if gone is not None:
            raise SendError(
                "too late to skip: the follow-up is already being sent or was sent.",
                code="too_late",
            )
        # A queued or paused follow-up is cancelled with the skip (QA R2 on #78).
        connection.execute(
            f"UPDATE email_sends SET status = 'cancelled', error_code = 'follow_up_skipped', "  # noqa: S608
            f"updated_at = ? WHERE follow_up_of_send_id IN ({marks}) "
            "AND status IN ('queued', 'paused')",
            (db.utc_now(), *prepared),
        )
        connection.execute(
            f"UPDATE follow_ups SET status = 'skipped', reason = 'student_skipped' "  # noqa: S608
            f"WHERE send_id IN ({marks})",
            prepared,
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="follow_up.skipped",
            outcome="success",
            target_type="email_draft",
            target_id=str(draft_id),
        )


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
