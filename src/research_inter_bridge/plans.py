"""Free sending plans (Phase 10f, ADR-029).

Every plan is free (task.md §15). A plan only sets the daily send cap:

* ``free``: ``RIB_PLAN_FREE_DAILY`` (default 20), for every student.
* ``established``: ``RIB_PLAN_ESTABLISHED_DAILY`` (default 50), granted by the
  Owner (:func:`grant`). Automatic promotion after a healthy sending history
  is behind ``RIB_PLAN_AUTO_PROMOTION`` (off by default). Since Phase 11f it
  uses real signals (:mod:`send_health`): at least 14 days and 20 first-contact
  emails, a hard-bounce rate of 5% or less over the last 50, no stop request in
  30 days, and full reply-tracking coverage. Missing signals are never healthy.
  An automatic promotion is taken back on a high bounce rate or a recent stop;
  re-promotion then needs the Owner (ADR-032).

No value can exceed :data:`config.PLAN_HARD_DAILY_MAX`.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from . import db, notifications, send_health
from .config import Settings
from .errors import SendError
from .sends import Limits

PLANS = ("free", "established")


def plan_of(connection: sqlite3.Connection, user_id: int) -> str:
    row = connection.execute("SELECT plan FROM user_plans WHERE user_id = ?", (user_id,)).fetchone()
    return "free" if row is None else str(row[0])


def limits_for(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
    promote: bool = False,
) -> Limits:
    """The caps for this student.

    ``promote`` is passed only on the queue path, so a read never changes a
    plan (QA n2 on #66).
    """

    if promote and settings.plan_auto_promotion:
        moment = now or datetime.now(UTC)
        _maybe_demote(connection, user_id, moment)
        _maybe_promote(connection, user_id, moment)
    plan = plan_of(connection, user_id)
    daily = settings.plan_established_daily if plan == "established" else settings.plan_free_daily
    return Limits(plan=plan, user_daily=daily, global_daily=settings.send_global_daily)


def grant(connection: sqlite3.Connection, *, user_id: int, plan: str, actor: str) -> None:
    """Set a student's plan (Owner action, audited)."""

    if plan not in PLANS:
        raise SendError(f"plan must be one of {', '.join(PLANS)}.", code="invalid_plan")
    if connection.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
        raise SendError(f"user {user_id} does not exist.", code="invalid_plan")
    with db.transaction(connection):
        connection.execute(
            "INSERT INTO user_plans (user_id, plan, source, since) VALUES (?, ?, 'owner', ?) "
            "ON CONFLICT (user_id) DO UPDATE SET plan = excluded.plan, source = 'owner', "
            "since = excluded.since",
            (user_id, plan, db.utc_now()),
        )
        audit_id = db.record_audit_event(
            connection,
            actor=actor,
            action="plan.granted",
            outcome="success",
            target_type="user",
            target_id=str(user_id),
            metadata={"plan": plan},
        )
        notifications.add(
            connection,
            user_id=user_id,
            kind="plan_changed",
            target_type="user",
            target_id=user_id,
            event_key=f"audit:{audit_id}",
        )


def _maybe_promote(connection: sqlite3.Connection, user_id: int, now: datetime) -> None:
    if plan_of(connection, user_id) != "free":
        return
    health = send_health.measure(connection, user_id=user_id, now=now, stop_early=True)
    if not health.eligible:
        return
    with db.transaction(connection):
        cursor = connection.execute(
            "INSERT INTO user_plans (user_id, plan, source, since) "
            "VALUES (?, 'established', 'auto', ?) ON CONFLICT (user_id) DO NOTHING",
            (user_id, now.isoformat()),
        )
        if cursor.rowcount:
            audit_id = db.record_audit_event(
                connection,
                actor="system",
                action="plan.promoted",
                outcome="success",
                target_type="user",
                target_id=str(user_id),
                # Counts only: no addresses or message content.
                metadata={
                    "plan": "established",
                    "sent": health.sent,
                    "window": health.window,
                    "hard_bounces": health.hard_bounces,
                    "stops_recent": health.stops_recent,
                },
            )
            notifications.add(
                connection,
                user_id=user_id,
                kind="plan_changed",
                target_type="user",
                target_id=user_id,
                event_key=f"audit:{audit_id}",
            )


#: Signals that take an automatic promotion back (Owner decision, ADR-032).
DEMOTE_ON = ("bounce_rate", "recent_stop", "recent_stop_corrected")


def _maybe_demote(connection: sqlite3.Connection, user_id: int, now: datetime) -> None:
    """Return an *automatically* promoted student to free on bad signals.

    Owner grants are never touched. The demotion row (source 'auto', plan
    'free') also stops a later automatic re-promotion: only the Owner can grant
    50 a day again, so a student cannot flip between plans.
    """

    row = connection.execute(
        "SELECT plan, source FROM user_plans WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None or row["plan"] != "established" or row["source"] != "auto":
        return
    health = send_health.measure(connection, user_id=user_id, now=now)
    found = [reason for reason in health.reasons if reason in DEMOTE_ON]
    if not found:
        return
    with db.transaction(connection):
        cursor = connection.execute(
            "UPDATE user_plans SET plan = 'free', since = ? "
            "WHERE user_id = ? AND plan = 'established' AND source = 'auto'",
            (now.isoformat(), user_id),
        )
        if cursor.rowcount:
            audit_id = db.record_audit_event(
                connection,
                actor="system",
                action="plan.demoted",
                outcome="success",
                target_type="user",
                target_id=str(user_id),
                metadata={
                    "plan": "free",
                    "reasons": found,
                    "window": health.window,
                    "hard_bounces": health.hard_bounces,
                    "stops_recent": health.stops_recent,
                },
            )
            notifications.add(
                connection,
                user_id=user_id,
                kind="plan_changed",
                target_type="user",
                target_id=user_id,
                event_key=f"audit:{audit_id}",
            )


def export_payload(connection: sqlite3.Connection, user_id: int) -> dict[str, object]:
    row = connection.execute(
        "SELECT plan, source, since FROM user_plans WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return {"plan": "free", "source": None, "since": None}
    return {"plan": str(row[0]), "source": str(row[1]), "since": str(row[2])}
