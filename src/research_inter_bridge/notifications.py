"""In-app notifications (Phase 12a, ADR-033).

A notification records that something happened: its kind, what it points at,
and when it was read. It holds no content. The screen looks up names and status
from the target, and a target that has gone shows as "no longer available".

Notifications are keyed on the event, not the target (QA B1 on #82): the same
kind of event happening again notifies again, while a retry of the same event
is a no-op.

| Kinds | ``event_key`` |
| --- | --- |
| ``reply_answerable``, ``reply_needs_review`` | ``reply:<id>`` |
| ``follow_up_ready`` | ``send:<original send id>`` |
| ``send_failed``, ``send_bounced``, ``send_unknown``, ``send_cancelled`` | ``send:<id>`` |
| ``account_needs_reauth``, ``reply_tracking_lost`` | ``account:<id>:<audit id>`` |
| ``plan_changed`` | ``audit:<id>`` |

:func:`add` runs inside the caller's transaction, so the event and its
notification commit together.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import db
from .errors import SendError

KINDS = (
    "reply_answerable",
    "reply_needs_review",
    "follow_up_ready",
    "send_failed",
    "send_bounced",
    "send_unknown",
    "send_cancelled",
    "account_needs_reauth",
    "reply_tracking_lost",
    "plan_changed",
)
#: The newest notifications shown; older ones stay until swept.
MAX_LISTED = 100
#: Retention: read ones after 90 days, unread ones after a year.
KEEP_READ = timedelta(days=90)
KEEP_UNREAD = timedelta(days=365)

#: Where each target type lives, to tell whether it still exists (QA n1 on #82).
_TABLES = {
    "email_reply": "email_replies",
    "email_send": "email_sends",
    "email_draft": "email_drafts",
    "email_account": "connected_email_accounts",
}


@dataclass(frozen=True)
class Notification:
    id: int
    kind: str
    target_type: str
    target_id: int | None
    created_at: str
    read_at: str | None
    #: False when the target was deleted since (reply sweep, draft deletion).
    available: bool
    #: For a send target: its draft, so the link opens it (QA m2 on #83).
    draft_id: int | None = None


def add(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    kind: str,
    target_type: str,
    target_id: int | None,
    event_key: str,
    now: datetime | None = None,
) -> None:
    """Record one event (inside the caller's transaction). A repeat key is a no-op."""

    if kind not in KINDS:
        raise ValueError(f"unknown notification kind {kind!r}")
    connection.execute(
        "INSERT INTO notifications (user_id, kind, target_type, target_id, event_key, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, kind, event_key) DO NOTHING",
        (
            user_id,
            kind,
            target_type,
            target_id,
            event_key,
            (now or datetime.now(UTC)).isoformat(),
        ),
    )


def for_reply(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    reply_id: int,
    send_id: int | None,
    cls: str,
    bounce_status: str | None,
) -> None:
    """The notification a newly classified reply deserves, if any."""

    if cls in ("positive", "meeting", "documents"):
        add(
            connection,
            user_id=user_id,
            kind="reply_answerable",
            target_type="email_reply",
            target_id=reply_id,
            event_key=f"reply:{reply_id}",
        )
    elif cls == "needs_review":
        add(
            connection,
            user_id=user_id,
            kind="reply_needs_review",
            target_type="email_reply",
            target_id=reply_id,
            event_key=f"reply:{reply_id}",
        )
    elif cls == "bounce" and send_id is not None and not (bounce_status or "").startswith("4."):
        # A temporary (4.x.x) failure is retried by the receiving server: not news.
        add(
            connection,
            user_id=user_id,
            kind="send_bounced",
            target_type="email_send",
            target_id=send_id,
            event_key=f"send:{send_id}",
        )


def listing(connection: sqlite3.Connection, *, user_id: int) -> tuple[Notification, ...]:
    rows = connection.execute(
        "SELECT id, kind, target_type, target_id, created_at, read_at FROM notifications "
        "WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (user_id, MAX_LISTED),
    ).fetchall()
    present: dict[str, set[int]] = {}
    send_drafts: dict[int, int] = {}
    for target_type, table in _TABLES.items():
        ids = sorted(
            {
                int(r["target_id"])
                for r in rows
                if r["target_type"] == target_type and r["target_id"] is not None
            }
        )
        if ids:
            marks = ", ".join("?" for _ in ids)
            column = "draft_id" if target_type == "email_send" else "NULL"
            found = connection.execute(
                f"SELECT id, {column} FROM {table} WHERE id IN ({marks})",  # noqa: S608 - fixed names
                ids,
            ).fetchall()
            present[target_type] = {int(r[0]) for r in found}
            if target_type == "email_send":
                send_drafts = {int(r[0]): int(r[1]) for r in found if r[1] is not None}
    return tuple(
        Notification(
            id=int(r["id"]),
            kind=str(r["kind"]),
            target_type=str(r["target_type"]),
            target_id=None if r["target_id"] is None else int(r["target_id"]),
            created_at=str(r["created_at"]),
            read_at=None if r["read_at"] is None else str(r["read_at"]),
            available=r["target_type"] not in _TABLES
            or (
                r["target_id"] is not None
                and int(r["target_id"]) in present.get(r["target_type"], set())
            ),
            draft_id=send_drafts.get(int(r["target_id"]))
            if r["target_type"] == "email_send" and r["target_id"] is not None
            else None,
        )
        for r in rows
    )


def unread_count(connection: sqlite3.Connection, *, user_id: int) -> int:
    row = connection.execute(
        "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL", (user_id,)
    ).fetchone()
    return int(row[0])


def mark_read(connection: sqlite3.Connection, *, user_id: int, notification_id: int) -> None:
    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE id = ? AND user_id = ?",
            (db.utc_now(), notification_id, user_id),
        )
    if cursor.rowcount == 0:
        raise SendError("that notification was not found.", code="notification_missing")


def mark_all_read(connection: sqlite3.Connection, *, user_id: int) -> int:
    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
            (db.utc_now(), user_id),
        )
    return int(cursor.rowcount)


def sweep(connection: sqlite3.Connection, *, now: datetime | None = None) -> int:
    moment = now or datetime.now(UTC)
    with db.transaction(connection):
        cursor = connection.execute(
            "DELETE FROM notifications WHERE (read_at IS NOT NULL AND read_at < ?) "
            "OR created_at < ?",
            ((moment - KEEP_READ).isoformat(), (moment - KEEP_UNREAD).isoformat()),
        )
    return int(cursor.rowcount)


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, object]]:
    """Kind, target, created and read times; no event key (QA nit on #82)."""

    return [
        {
            "kind": str(r["kind"]),
            "target_type": str(r["target_type"]),
            "target_id": r["target_id"],
            "created_at": str(r["created_at"]),
            "read_at": r["read_at"],
        }
        for r in connection.execute(
            "SELECT kind, target_type, target_id, created_at, read_at FROM notifications "
            "WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
    ]
