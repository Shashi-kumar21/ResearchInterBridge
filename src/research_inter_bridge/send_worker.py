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
* **Guardrails at claim** (:mod:`sendpolicy`): per-account spacing with
  jitter, the warm-up ceiling and the 5-per-university cap. A held send moves
  its ``send_after`` forward with a ``hold_reason`` and costs no attempt.
* **Pause, don't loop.** A hard provider failure (reconnect needed, operator
  misconfiguration) pauses the send, and for a reconnect every queued send of
  that account. The student resumes it after the fix.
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
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo

from . import (
    cv,
    cvpdf,
    db,
    drafts,
    email_accounts,
    followups,
    gmail_send,
    lint,
    mime,
    notifications,
    plans,
    profiles,
    replies,
    reply_check,
    schedule,
    sendpolicy,
    suppression,
    timezones,
)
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
#: Retention sweep for reply rows about once a day (and at start-up).
SWEEP_EVERY = 12 * 60 * 24
BATCH = 10
#: The Free plan cap, used when no settings are passed (tests).
DEFAULT_PLAN_CAP = 20
#: Hard failures that pause instead of failing (task.md §14.3).
PAUSE_CODES = frozenset({"gmail_reauth_needed", "gmail_service_misconfigured"})


@dataclass(frozen=True, slots=True)
class Prepared:
    raw: bytes
    account_id: int
    #: For a follow-up: the original Gmail thread to send into.
    thread_id: str | None = None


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
            _notify_send(connection, int(row["user_id"]), int(row["id"]), "unknown")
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


def university_zone(connection: sqlite3.Connection, row: sqlite3.Row) -> tzinfo:
    """The university's zone (confirmed or country default), else UTC for the day count."""

    zone = timezones.zone_for(
        connection,
        user_id=int(row["user_id"]),
        university_key=row["university_key"],
        country=row["recipient_country"],
    )
    return zone if zone is not None else UTC


def _release(
    connection: sqlite3.Connection, row: sqlite3.Row, settings: Settings | None
) -> Callable[[datetime], datetime] | None:
    """Day-level holds release at the recipient's next recommended slot, if the zone is known."""

    zone = timezones.zone_for(
        connection,
        user_id=int(row["user_id"]),
        university_key=row["university_key"],
        country=row["recipient_country"],
    )
    if zone is None:
        return None
    code = timezones.country_code(row["recipient_country"])
    closures = schedule.load_closures(settings.closures_file if settings else None)

    def release(moment: datetime) -> datetime:
        return schedule.recommend(
            moment,
            zone,
            country_code=code,
            university=row["university_key"],
            closures=closures,
            seasonal=False,
        ).at

    return release


def claim(
    connection: sqlite3.Connection,
    send_id: int,
    *,
    now: datetime,
    settings: Settings | None = None,
) -> sqlite3.Row | None:
    """Claim one due row, or ``None`` if it was taken, undone or held.

    The guardrails run in the same transaction as the claim, so two workers
    can't both pass them. A held row gets a later ``send_after`` and a
    ``hold_reason``; its ``attempts`` is unchanged (QA point 6).
    """

    with db.transaction(connection):
        row = connection.execute(
            "SELECT * FROM email_sends WHERE id = ? AND status = 'queued' AND send_after <= ?",
            (send_id, _iso(now)),
        ).fetchone()
        if row is None:
            return None
        limits = (
            plans.limits_for(connection, settings, user_id=int(row["user_id"]))
            if settings is not None
            else None
        )
        hold = sendpolicy.check(
            connection,
            row,
            now=now,
            plan_cap=limits.user_daily if limits else DEFAULT_PLAN_CAP,
            global_cap=limits.global_daily if limits else None,
            university_zone=university_zone(connection, row),
            release=_release(connection, row, settings),
        )
        if hold is not None:
            connection.execute(
                "UPDATE email_sends SET send_after = ?, hold_reason = ?, updated_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (_iso(hold.until), hold.reason, _iso(now), send_id),
            )
            return None
        connection.execute(
            "UPDATE email_sends SET status = 'sending', attempts = attempts + 1, "
            "claimed_at = ?, hold_reason = NULL, updated_at = ? WHERE id = ? AND status = 'queued'",
            (_iso(now), _iso(now), send_id),
        )
        claimed: sqlite3.Row = connection.execute(
            "SELECT * FROM email_sends WHERE id = ?", (send_id,)
        ).fetchone()
        return claimed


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
    suppression.require_not_suppressed(connection, user_id=user_id, address=version.recipient)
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
    in_reply_to, thread_id = None, None
    if version.follow_up_of_send_id is not None:
        # A follow-up is re-checked here too: any reply, bounce or stop since it
        # was prepared cancels it (Phase 11d).
        followups.require_still_wanted(
            connection,
            user_id=user_id,
            send_id=version.follow_up_of_send_id,
            now=now,
            exclude_send_id=int(row["id"]),
        )
        in_reply_to, thread_id = followups.thread_headers(
            connection, version.follow_up_of_send_id, account.id
        )
    references: tuple[str, ...] = ()
    if version.reply_to_reply_id is not None:
        in_reply_to, references, thread_id = replies.thread_for(
            connection, version.reply_to_reply_id, account.id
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
        in_reply_to=in_reply_to,
        references=references,
    )
    return Prepared(raw=raw, account_id=account.id, thread_id=thread_id)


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
        sent = gmail_send.send_full(
            connection,
            vault,
            settings,
            user_id=user_id,
            account_id=prepared.account_id,
            raw=prepared.raw,
            call=call,
            thread_id=prepared.thread_id,
        )
    except gmail_send.GmailError as exc:
        if exc.code == "gmail_outcome_unknown":
            return _finish(connection, row, "unknown", exc.code, moment)
        if exc.code in PAUSE_CODES:
            return _pause(connection, row, exc.code, moment)
        if exc.retryable and int(row["attempts"]) < MAX_ATTEMPTS:
            return _retry(connection, row, exc.code, moment)
        return _finish(connection, row, "failed", exc.code, moment)
    except SendError as exc:
        # A send-time rule failed before anything reached Gmail.
        if exc.code == "send_reauth_needed":
            return _pause(connection, row, exc.code, moment)
        status = "failed" if exc.code.startswith(("mime_", "cv_pdf_")) else "cancelled"
        return _finish(connection, row, status, exc.code, moment)
    except Exception:  # noqa: BLE001 - one bad row must not stop the worker
        logger.exception("send %s failed unexpectedly", send_id)
        status = "unknown" if handed_over else "failed"
        return _finish(connection, row, status, "internal_error", moment)
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_sends SET status = 'sent', gmail_message_id = ?, gmail_thread_id = ?, "
            "error_code = NULL, updated_at = ? WHERE id = ? AND status = 'sending'",
            (sent.message_id, sent.thread_id, _iso(moment), send_id),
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
                "gmail_message_id": sent.message_id,
            },
        )
    return "sent"


def _retry(connection: sqlite3.Connection, row: sqlite3.Row, code: str, moment: datetime) -> str:
    delay = BACKOFF[min(int(row["attempts"]), len(BACKOFF)) - 1]
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_sends SET status = 'queued', send_after = ?, error_code = ?, "
            "hold_reason = NULL, updated_at = ? WHERE id = ? AND status = 'sending'",
            (_iso(moment + delay), code, _iso(moment), int(row["id"])),
        )
    return "queued"


def _pause(connection: sqlite3.Connection, row: sqlite3.Row, code: str, moment: datetime) -> str:
    """Pause this send; for a reconnect, also every queued send from the account."""

    with db.transaction(connection):
        connection.execute(
            "UPDATE email_sends SET status = 'paused', error_code = ?, updated_at = ? "
            "WHERE id = ? AND status = 'sending'",
            (code, _iso(moment), int(row["id"])),
        )
        if code != "gmail_service_misconfigured" and row["sender_account_id"] is not None:
            connection.execute(
                "UPDATE email_sends SET status = 'paused', error_code = ?, updated_at = ? "
                "WHERE sender_account_id = ? AND status = 'queued'",
                (code, _iso(moment), int(row["sender_account_id"])),
            )
        _audit(
            connection,
            int(row["user_id"]),
            int(row["id"]),
            "email.send_paused",
            {"draft_id": int(row["draft_id"]), "error_code": code},
        )
    return "paused"


def _finish(
    connection: sqlite3.Connection, row: sqlite3.Row, status: str, code: str, moment: datetime
) -> str:
    with db.transaction(connection):
        changed = connection.execute(
            "UPDATE email_sends SET status = ?, error_code = ?, updated_at = ? "
            "WHERE id = ? AND status = 'sending'",
            (status, code, _iso(moment), int(row["id"])),
        ).rowcount
        _audit(
            connection,
            int(row["user_id"]),
            int(row["id"]),
            f"email.send_{status}",
            {"draft_id": int(row["draft_id"]), "error_code": code},
        )
        if changed:
            # The row is gone when the account was deleted mid-send (Phase 12d):
            # there is no one left to notify.
            _notify_send(connection, int(row["user_id"]), int(row["id"]), status, code)
    return status


#: Cancels the student caused themselves: no notification (QA m1 on #83).
STUDENT_CAUSED = ("draft_changed", "approval_withdrawn", "follow_up_skipped", "undone")


def _notify_send(
    connection: sqlite3.Connection, user_id: int, send_id: int, status: str, code: str = ""
) -> None:
    """A failed, unknown or system-cancelled outcome is news for the student."""

    if status in ("failed", "unknown") or (status == "cancelled" and code not in STUDENT_CAUSED):
        notifications.add(
            connection,
            user_id=user_id,
            kind=f"send_{status}",
            target_type="email_send",
            target_id=send_id,
            event_key=f"send:{send_id}",
        )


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
        row = claim(connection, send_id, now=clock(), settings=settings)
        if row is None:
            continue
        claimed += 1
        deliver(connection, settings, row, now=clock(), call=call)
    return claimed


async def run_forever(settings: Settings, stop: asyncio.Event) -> None:
    """The lifespan task: poll every few seconds until ``stop`` is set."""

    def tick(recover: bool, sweep: bool) -> None:
        with db.session(settings.database_path) as connection:
            if recover:
                recover_stale(connection)
                # Reply checks (ADR-031): about once a minute, each account at most
                # every 15 minutes.
                reply_check.run_due(connection, settings)
                followups.prepare_due(connection, settings)
            if sweep:
                reply_check.sweep(connection)
                notifications.sweep(connection)
            run_once(connection, settings)

    polls = 0
    while not stop.is_set():
        try:
            await asyncio.to_thread(tick, polls % RECOVER_EVERY == 0, polls % SWEEP_EVERY == 0)
        except Exception:  # noqa: BLE001 - keep polling; the error is logged
            logger.exception("send worker tick failed")
        polls += 1
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
