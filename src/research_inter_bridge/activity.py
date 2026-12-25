"""A student's own activity history (Phase 12c, ADR-033).

Only events about this student (``audit_events.subject_user_id``), only actions
from :data:`ALLOWED`, and never the metadata: the action, its outcome, when,
and what it points at. Internal events (LLM calls, cache reuse, research
refreshes, migrations) are not shown.

Events from before migration 35 appear when they could be linked to the
student (their own actor, a user id they carried, or a user target); earlier
system events that could not be linked are not shown, and the screen says so.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

#: Actions a student may see about themselves.
ALLOWED = (
    "account.registered",
    "password.changed",
    "session.created",
    "session.revoked",
    "session.revoked_all",
    "login.failed",
    "consent.recorded",
    "profile.updated",
    "profile.fact_confirmed",
    "profile.fact_rejected",
    "document.uploaded",
    "document.parsed",
    "document.parse_failed",
    "document.deleted",
    "cv.original_created",
    "cv.analysed",
    "cv.version_approved",
    "draft.approved",
    "draft.approval_withdrawn",
    "email.send_queued",
    "email.send_cancelled",
    "email.send_resumed",
    "email.sends_resumed",
    "email.send_failed",
    "email.send_unknown",
    "email_account.connected",
    "email_account.disconnected",
    "email_account.needs_reauth",
    "email_account.reply_tracking",
    "email_account.reply_tracking_lost",
    "reply.reclassified",
    "follow_up.prepared",
    "follow_up.skipped",
    "suppression.added",
    "suppression.removed",
    "plan.granted",
    "plan.promoted",
    "plan.demoted",
)
PAGE = 50


@dataclass(frozen=True)
class Event:
    id: int
    action: str
    outcome: str
    occurred_at: str
    target_type: str | None
    target_id: str | None


def page(
    connection: sqlite3.Connection, *, user_id: int, before: int | None = None
) -> tuple[tuple[Event, ...], int | None]:
    """The newest :data:`PAGE` events before ``before`` (an event id), and the
    cursor for the next page (None at the end). Keyset paging on the id."""

    marks = ", ".join("?" for _ in ALLOWED)
    rows = connection.execute(
        "SELECT id, action, outcome, occurred_at, target_type, target_id FROM audit_events "  # noqa: S608
        f"WHERE subject_user_id = ? AND action IN ({marks}) AND id < ? "
        "ORDER BY id DESC LIMIT ?",
        (user_id, *ALLOWED, before if before is not None else 2**62, PAGE + 1),
    ).fetchall()
    events = tuple(
        Event(
            id=int(r["id"]),
            action=str(r["action"]),
            outcome=str(r["outcome"]),
            occurred_at=str(r["occurred_at"]),
            target_type=None if r["target_type"] is None else str(r["target_type"]),
            target_id=None if r["target_id"] is None else str(r["target_id"]),
        )
        for r in rows[:PAGE]
    )
    following = events[-1].id if len(rows) > PAGE else None
    return events, following
