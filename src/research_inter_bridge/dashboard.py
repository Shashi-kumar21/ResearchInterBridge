"""The dashboard home: every workflow's state, in counts (Phase 12b, task.md §3.14).

One aggregate in a fixed number of indexed queries, whatever the data volume
(a test counts the statements, QA n2 on #82). Every number is a count of stored
rows; nothing is estimated. Each block names the table it comes from.

| Block | Source |
| --- | --- |
| profile | ``student_profiles`` (completeness), ``profile_facts`` |
| documents | ``student_documents`` |
| cv | ``cv_versions``, ``cv_suggestions`` |
| shortlist, deadlines | ``shortlist_items``, ``programs`` |
| drafts | ``email_drafts``, ``draft_versions``, ``email_approvals`` |
| sends | ``email_sends`` (status), ``email_replies`` (hard bounces) |
| replies | ``email_replies`` (current class) |
| follow-ups | ``follow_ups``, ``email_sends`` |
| accounts | ``connected_email_accounts`` |
| plan | ``user_plans``, :func:`send_health.measure` |
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from . import notifications, plans, profiles, send_health
from .config import Settings
from .errors import ProfileNotFoundError

#: Deadlines shown on the home screen.
DEADLINES = 5


@dataclass(frozen=True)
class Deadline:
    program_id: int
    name: str
    closing_date: str
    status: str
    official_url: str | None
    last_checked_at: str | None


@dataclass(frozen=True)
class Dashboard:
    #: False for a new student who has not saved a profile yet (QA B1 on #84).
    has_profile: bool
    profile_percent: int
    profile_missing: tuple[str, ...]
    facts: dict[str, int]
    documents: dict[str, int]
    cv_versions: int
    cv_approved: int
    cv_suggestions_pending: int
    shortlist: dict[str, int]
    deadlines: tuple[Deadline, ...]
    drafts: dict[str, int]
    sends: dict[str, int]
    replies: dict[str, int]
    follow_ups_pending: int
    accounts: dict[str, int]
    plan: str
    daily_cap: int
    health_reasons: tuple[str, ...]
    notifications_unread: int


def _grouped(
    connection: sqlite3.Connection, sql: str, params: tuple[object, ...]
) -> dict[str, int]:
    return {str(row[0]): int(row[1]) for row in connection.execute(sql, params)}


def build(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
) -> Dashboard:
    moment = now or datetime.now(UTC)
    try:
        completeness = profiles.completeness(profiles.load_profile(connection, user_id))
        has_profile = True
    except ProfileNotFoundError:
        # A new student: the home screen starts with the profile, everything else is 0.
        completeness = profiles.Completeness(
            percent=0,
            missing=tuple(label for label, _ in profiles.COMPLETENESS_FIELDS.values()),
        )
        has_profile = False
    facts = _grouped(
        connection,
        "SELECT status, COUNT(*) FROM profile_facts WHERE user_id = ? GROUP BY status",
        (user_id,),
    )
    documents = _grouped(
        connection,
        "SELECT status, COUNT(*) FROM student_documents WHERE user_id = ? GROUP BY status",
        (user_id,),
    )
    cv = connection.execute(
        "SELECT COUNT(*), COUNT(approved_at), "
        "(SELECT COUNT(*) FROM cv_suggestions WHERE user_id = ? AND status = 'pending') "
        "FROM cv_versions WHERE user_id = ?",
        (user_id, user_id),
    ).fetchone()
    shortlist = _grouped(
        connection,
        "SELECT target_type, COUNT(*) FROM shortlist_items WHERE user_id = ? "
        "AND status = 'shortlisted' GROUP BY target_type",
        (user_id,),
    )
    deadlines = tuple(
        Deadline(
            program_id=int(r["id"]),
            name=str(r["name"]),
            closing_date=str(r["closing_date"]),
            status=str(r["status"]),
            official_url=r["official_url"],
            last_checked_at=r["last_checked_at"],
        )
        for r in connection.execute(
            "SELECT p.id, p.name, p.closing_date, p.status, p.official_url, p.last_checked_at "
            "FROM shortlist_items AS s JOIN programs AS p ON p.id = s.target_id "
            "WHERE s.user_id = ? AND s.target_type = 'program' AND s.status = 'shortlisted' "
            "AND p.closing_date IS NOT NULL AND p.closing_date >= ? "
            "ORDER BY p.closing_date, p.id LIMIT ?",
            (user_id, moment.date().isoformat(), DEADLINES),
        )
    )
    # A draft is approved when its newest version holds an approval. The content
    # hash is not compared here: the migration-17 triggers delete an approval on
    # any edit, as drafts.summaries() relies on too (QA n1 on #84).
    draft_row = connection.execute(
        "SELECT COUNT(*), SUM(EXISTS (SELECT 1 FROM email_approvals AS a "
        "JOIN draft_versions AS v ON v.id = a.draft_version_id WHERE a.draft_id = d.id "
        "AND v.version_no = (SELECT MAX(version_no) FROM draft_versions WHERE draft_id = d.id))) "
        "FROM email_drafts AS d WHERE d.user_id = ?",
        (user_id,),
    ).fetchone()
    drafts = {"total": int(draft_row[0]), "approved": int(draft_row[1] or 0)}
    sends = _grouped(
        connection,
        "SELECT status, COUNT(*) FROM email_sends WHERE user_id = ? GROUP BY status",
        (user_id,),
    )
    replies = _grouped(
        connection,
        "SELECT class, COUNT(*) FROM email_replies WHERE user_id = ? GROUP BY class",
        (user_id,),
    )
    # Hard bounces on any email (first contact, follow-up or response); the
    # first-contact rate behind the plan is send_health's (QA n2 on #84).
    sends["bounced"] = int(
        connection.execute(
            "SELECT COUNT(DISTINCT send_id) FROM email_replies WHERE user_id = ? "
            "AND class = 'bounce' AND (bounce_status IS NULL OR bounce_status NOT LIKE '4.%')",
            (user_id,),
        ).fetchone()[0]
    )
    # Prepared and not yet sent or waiting to be sent.
    follow_ups_pending = int(
        connection.execute(
            "SELECT COUNT(*) FROM follow_ups AS f WHERE f.user_id = ? AND f.status = 'prepared' "
            "AND NOT EXISTS (SELECT 1 FROM email_sends AS s WHERE s.follow_up_of_send_id = "
            "f.send_id AND s.status IN ('queued', 'sending', 'sent', 'paused', 'unknown'))",
            (user_id,),
        ).fetchone()[0]
    )
    account_row = connection.execute(
        "SELECT COUNT(*), SUM(needs_reauth), SUM(reply_tracking) "
        "FROM connected_email_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    accounts = {
        "connected": int(account_row[0]),
        "needs_reauth": int(account_row[1] or 0),
        "reply_tracking": int(account_row[2] or 0),
    }
    limits = plans.limits_for(connection, settings, user_id=user_id)  # read only: never promotes
    health = send_health.measure(connection, user_id=user_id, now=moment)
    return Dashboard(
        has_profile=has_profile,
        profile_percent=completeness.percent,
        profile_missing=completeness.missing,
        facts=facts,
        documents=documents,
        cv_versions=int(cv[0]),
        cv_approved=int(cv[1]),
        cv_suggestions_pending=int(cv[2]),
        shortlist=shortlist,
        deadlines=deadlines,
        drafts=drafts,
        sends=sends,
        replies=replies,
        follow_ups_pending=follow_ups_pending,
        accounts=accounts,
        plan=limits.plan,
        daily_cap=limits.user_daily,
        health_reasons=health.reasons,
        notifications_unread=notifications.unread_count(connection, user_id=user_id),
    )
