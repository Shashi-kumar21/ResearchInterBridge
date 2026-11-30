"""Claim-time sending guardrails (Phase 10g, ADR-029, task.md §14.3).

All of them are checked inside the worker's claim transaction, so parallel
workers can't race past them:

* **Spacing:** at least :data:`SPACING` plus a jitter of 0–30 s between two
  claims from the same Gmail account. The jitter is seeded by
  ``(account_id, UTC date)``, so tests are deterministic.
* **Account ceiling with warm-up:** a newly used account ramps over its first
  :data:`WARMUP_DAYS` sending days from :data:`WARMUP_START` per day up to the
  student's plan cap. The ceiling is the minimum of the plan cap and the
  warm-up step, over a rolling 24 hours.
* **Daily caps at claim:** the student's plan cap and the global cap are
  checked again on the claim day (UTC), so a hold can never push a send into
  a day that is already full (QA n1 on #67). Excess waits until the next UTC
  midnight.
* **University cap:** at most :data:`UNIVERSITY_DAILY_CAP` initial emails per
  student per university per university-local calendar day, across all of
  the student's accounts. It is counted on the claim day, so a re-queued or
  scheduled send is counted once, on the day it actually goes out.

A held send is never spun. Its ``send_after`` always moves strictly forward,
the hold costs no attempt, and ``hold_reason`` tells the student why.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

SPACING = timedelta(seconds=90)
JITTER_SECONDS = 30
WARMUP_START = 5
WARMUP_DAYS = 7
UNIVERSITY_DAILY_CAP = 5
LOCAL_MORNING = time(9, 0)
WINDOW = timedelta(hours=24)
#: Claimed rows that count toward the ceilings (they may have reached Gmail).
CLAIMED = ("sending", "sent", "unknown")


@dataclass(frozen=True, slots=True)
class Hold:
    """Why a due send must wait, and until when (always later than now)."""

    reason: str
    until: datetime


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def jitter_seconds(account_id: int, day: date) -> int:
    digest = hashlib.sha256(f"{account_id}:{day.isoformat()}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % (JITTER_SECONDS + 1)


def spacing_for(account_id: int, day: date) -> timedelta:
    return SPACING + timedelta(seconds=jitter_seconds(account_id, day))


def warmup_ceiling(sending_days_before_today: int, plan_cap: int) -> int:
    """5 per day on the first sending day, rising evenly to the plan cap on day 7."""

    if sending_days_before_today >= WARMUP_DAYS - 1:
        return plan_cap
    start = min(WARMUP_START, plan_cap)
    step = (plan_cap - start) * sending_days_before_today / (WARMUP_DAYS - 1)
    return min(plan_cap, start + int(step))


def normalise_university(name: str | None) -> str | None:
    if not name or not name.strip():
        return None
    return " ".join(name.casefold().split())


def local_day_bounds(moment: datetime, zone: tzinfo) -> tuple[datetime, datetime]:
    """The UTC start and end of the calendar day containing ``moment`` in ``zone``."""

    local = moment.astimezone(zone)
    start = datetime.combine(local.date(), time(0, 0), tzinfo=zone)
    end = datetime.combine(local.date() + timedelta(days=1), time(0, 0), tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def next_local_morning(moment: datetime, zone: tzinfo) -> datetime:
    """09:00 on the next calendar day in ``zone`` (always after ``moment``)."""

    local = moment.astimezone(zone)
    return datetime.combine(
        local.date() + timedelta(days=1), LOCAL_MORNING, tzinfo=zone
    ).astimezone(UTC)


def _count(connection: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> int:
    return int(connection.execute(sql, params).fetchone()[0])


def check(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    now: datetime,
    plan_cap: int,
    university_zone: tzinfo,
    global_cap: int | None = None,
    release: Callable[[datetime], datetime] | None = None,
) -> Hold | None:
    """The first guardrail that holds this due row, or ``None`` to claim it.

    Must run inside the claim transaction. ``release`` moves a day-level hold
    (plan, global or university cap) to the recipient's next recommended slot
    (QA nit on #67). It may only move the time later.
    """

    def later(moment: datetime) -> datetime:
        return max(moment, release(moment)) if release is not None else moment

    placeholders = ", ".join("?" for _ in CLAIMED)
    day_start = datetime.combine(now.astimezone(UTC).date(), time(0, 0), tzinfo=UTC)
    day_bounds = (iso(day_start), iso(day_start + timedelta(days=1)))
    midnight = day_start + timedelta(days=1)
    student_today = _count(
        connection,
        f"SELECT COUNT(*) FROM email_sends WHERE user_id = ? AND status IN ({placeholders}) "  # noqa: S608
        f"AND claimed_at >= ? AND claimed_at < ?",
        (int(row["user_id"]), *CLAIMED, *day_bounds),
    )
    if student_today >= plan_cap:
        return Hold("plan_daily_cap", later(midnight))
    if global_cap is not None:
        everyone_today = _count(
            connection,
            f"SELECT COUNT(*) FROM email_sends WHERE status IN ({placeholders}) "  # noqa: S608
            f"AND claimed_at >= ? AND claimed_at < ?",
            (*CLAIMED, *day_bounds),
        )
        if everyone_today >= global_cap:
            return Hold("global_daily_cap", later(midnight))
    account_id = row["sender_account_id"]
    if account_id is not None:
        account_id = int(account_id)
        last = connection.execute(
            f"SELECT MAX(claimed_at) FROM email_sends WHERE sender_account_id = ? "  # noqa: S608
            f"AND status IN ({placeholders})",
            (account_id, *CLAIMED),
        ).fetchone()[0]
        if last is not None:
            ready = datetime.fromisoformat(str(last)) + spacing_for(account_id, now.date())
            if now < ready:
                return Hold("spacing", ready)

        today = datetime.combine(now.astimezone(UTC).date(), time(0, 0), tzinfo=UTC)
        days = _count(
            connection,
            f"SELECT COUNT(DISTINCT substr(claimed_at, 1, 10)) FROM email_sends "  # noqa: S608
            f"WHERE sender_account_id = ? AND status IN ({placeholders}) AND claimed_at < ?",
            (account_id, *CLAIMED, iso(today)),
        )
        ceiling = warmup_ceiling(days, plan_cap)
        since = iso(now - WINDOW)
        used = _count(
            connection,
            f"SELECT COUNT(*) FROM email_sends WHERE sender_account_id = ? "  # noqa: S608
            f"AND status IN ({placeholders}) AND claimed_at > ?",
            (account_id, *CLAIMED, since),
        )
        if used >= ceiling:
            oldest = connection.execute(
                f"SELECT MIN(claimed_at) FROM email_sends WHERE sender_account_id = ? "  # noqa: S608
                f"AND status IN ({placeholders}) AND claimed_at > ?",
                (account_id, *CLAIMED, since),
            ).fetchone()[0]
            until = datetime.fromisoformat(str(oldest)) + WINDOW + timedelta(seconds=1)
            return Hold("account_ceiling", max(until, now + timedelta(seconds=1)))

    university = row["university_key"]
    if university is not None:
        start, end = local_day_bounds(now, university_zone)
        today_count = _count(
            connection,
            f"SELECT COUNT(*) FROM email_sends WHERE user_id = ? AND university_key = ? "  # noqa: S608
            f"AND status IN ({placeholders}) AND claimed_at >= ? AND claimed_at < ?",
            (int(row["user_id"]), university, *CLAIMED, iso(start), iso(end)),
        )
        if today_count >= UNIVERSITY_DAILY_CAP:
            return Hold("university_cap", later(next_local_morning(now, university_zone)))
    return None


@dataclass(frozen=True, slots=True)
class AccountUsage:
    """For the accounts screen: where an account is in its warm-up."""

    sending_days: int
    warmup_day: int | None  # 1-7 while warming up, None once done
    ceiling: int
    sent_last_24h: int


def account_usage(
    connection: sqlite3.Connection, *, account_id: int, plan_cap: int, now: datetime
) -> AccountUsage:
    placeholders = ", ".join("?" for _ in CLAIMED)
    today = datetime.combine(now.astimezone(UTC).date(), time(0, 0), tzinfo=UTC)
    days = _count(
        connection,
        f"SELECT COUNT(DISTINCT substr(claimed_at, 1, 10)) FROM email_sends "  # noqa: S608
        f"WHERE sender_account_id = ? AND status IN ({placeholders}) AND claimed_at < ?",
        (account_id, *CLAIMED, iso(today)),
    )
    used = _count(
        connection,
        f"SELECT COUNT(*) FROM email_sends WHERE sender_account_id = ? "  # noqa: S608
        f"AND status IN ({placeholders}) AND claimed_at > ?",
        (account_id, *CLAIMED, iso(now - WINDOW)),
    )
    warming = days < WARMUP_DAYS - 1
    return AccountUsage(
        sending_days=days,
        warmup_day=days + 1 if warming else None,
        ceiling=warmup_ceiling(days, plan_cap),
        sent_last_24h=used,
    )
