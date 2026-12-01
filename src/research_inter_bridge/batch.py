"""Batch review and approval (task.md §3.9, ADR-030).

* **Generate:** at most :data:`MAX_BATCH` professors per call, each of whom
  must be on the student's shortlist (``not_shortlisted`` otherwise). Each
  draft is built from the shared cache (no network); one failure doesn't stop
  the rest.
* **Review:** one batched read of current versions and approvals, one batched
  faculty read, one account list and one CV list. No per-draft history loads.
* **Approve:** each listed ``(draft_id, version_no)`` goes through the normal
  :func:`drafts.approve`, so every draft gets its own approval bound to its
  exact version, recipient, sender and attachment. It is never blanket:
  unlisted, newer or other students' drafts are never approved. A repeated
  call is idempotent, and ``batch_id`` appears only in audit metadata.
* **Dry run:** before "Schedule all", the student sees which drafts go when and
  which a plan or university limit will refuse or hold.
* **Send:** each approved draft goes through :func:`sends.queue`, idempotent per
  approval, so a double click never double-queues.

Results are per item. Each item ends in a clear state, so the student never
has to guess what was approved or queued.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import (
    cv,
    drafts,
    email_accounts,
    faculty,
    lint,
    plans,
    schedule,
    send_timing,
    sendpolicy,
    sends,
    shortlist,
    suppression,
)
from . import timezones as tz
from .config import Settings
from .errors import ResearchInterBridgeError, SendError

MAX_BATCH = 25


@dataclass(frozen=True, slots=True)
class ItemResult:
    """The final state of one item in a batch call."""

    id: int  # faculty id for generate, draft id otherwise
    ok: bool
    code: str | None = None
    message: str | None = None
    draft_id: int | None = None
    send_id: int | None = None
    send_after: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewItem:
    draft_id: int
    version_no: int
    target_id: int
    professor: str
    university: str | None
    recipient: str | None
    subject: str
    body: str
    sender_email: str | None
    cv_label: str | None
    evidence: tuple[dict[str, str], ...]
    flags: tuple[str, ...]
    lint: tuple[lint.Finding, ...]
    approved: bool
    zone: str | None
    recommended_at: str | None
    recommended_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Preview:
    items: tuple[ItemResult, ...]
    summary: dict[str, int] = field(default_factory=dict)


def _bounded(ids: Sequence[int]) -> list[int]:
    unique = list(dict.fromkeys(int(i) for i in ids))
    if not unique:
        raise SendError("choose at least one draft.", code="batch_empty")
    if len(unique) > MAX_BATCH:
        raise SendError(f"at most {MAX_BATCH} drafts per batch.", code="batch_too_large")
    return unique


def _failure(item_id: int, exc: ResearchInterBridgeError, **extra: object) -> ItemResult:
    code = str(getattr(exc, "code", "batch_item_failed"))
    return ItemResult(id=item_id, ok=False, code=code, message=str(exc), **extra)  # type: ignore[arg-type]


def generate(
    connection: sqlite3.Connection, *, user_id: int, faculty_ids: Sequence[int]
) -> tuple[ItemResult, ...]:
    results: list[ItemResult] = []
    shortlisted = {
        target
        for target, status in shortlist.statuses(connection, user_id, "faculty").items()
        if status == "shortlisted"
    }
    for faculty_id in _bounded(faculty_ids):
        if faculty_id not in shortlisted:
            results.append(
                ItemResult(
                    id=faculty_id,
                    ok=False,
                    code="not_shortlisted",
                    message="shortlist this professor first.",
                )
            )
            continue
        try:
            draft = drafts.generate(connection, user_id=user_id, faculty_id=faculty_id)
        except ResearchInterBridgeError as exc:
            results.append(_failure(faculty_id, exc))
            continue
        results.append(ItemResult(id=faculty_id, ok=True, draft_id=draft.id))
    return tuple(results)


def review(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    draft_ids: Sequence[int],
    now: datetime | None = None,
) -> tuple[ReviewItem, ...]:
    moment = now or datetime.now(UTC)
    ids = _bounded(draft_ids)
    current = drafts.current_drafts(connection, user_id=user_id, draft_ids=ids)
    members = {
        m.id: m
        for m in faculty._load_faculty(
            connection,
            sorted({d.target_id for d in current.values()}),
            now=moment,
            include_publications=False,
        )
    }
    senders = {a.id: a.email for a in email_accounts.list_accounts(connection, user_id=user_id)}
    cvs = {v.id: v for v in cv.list_versions(connection, user_id=user_id)}
    closures = schedule.load_closures(settings.closures_file)
    items: list[ReviewItem] = []
    for draft_id in ids:
        found = current.get(draft_id)
        if found is None:
            continue  # not the student's: never shown
        version = found.current
        member = members.get(found.target_id)
        university = member.institution if member else None
        key = sendpolicy.normalise_university(university)
        picked = tz.choice(
            connection,
            user_id=user_id,
            university_key=key,
            country=member.country if member else None,
        )
        slot = (
            schedule.recommend(
                moment,
                ZoneInfo(picked.zone),
                country_code=picked.country_code,
                university=key,
                closures=closures,
            )
            if picked.zone
            else None
        )
        cv_version = cvs.get(version.cv_version_id) if version.cv_version_id else None
        items.append(
            ReviewItem(
                draft_id=draft_id,
                version_no=version.version_no,
                target_id=found.target_id,
                professor=member.full_name if member else "a professor no longer in the cache",
                university=university,
                recipient=version.recipient,
                subject=version.subject,
                body=version.body,
                sender_email=senders.get(version.sender_account_id)
                if version.sender_account_id
                else None,
                cv_label=(
                    f"{'Tailored' if cv_version.kind != 'original' else 'Original'} CV "
                    f"from {cv_version.created_at[:10]}"
                )
                if cv_version
                else None,
                evidence=tuple(version.evidence),
                flags=tuple(version.flags),
                lint=drafts.lint_version(
                    connection,
                    user_id=user_id,
                    draft_id=draft_id,
                    version=version,
                    require_sender=settings.gmail_enabled,
                ),
                approved=found.approval is not None,
                zone=picked.zone,
                recommended_at=slot.at.astimezone(UTC).isoformat() if slot else None,
                recommended_reasons=slot.reasons if slot else (),
            )
        )
    return tuple(items)


def approve(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    items: Sequence[tuple[int, int]],
    now: datetime | None = None,
) -> tuple[ItemResult, ...]:
    """Approve each listed ``(draft_id, version_no)``; never anything else."""

    if len({draft_id for draft_id, _ in items}) != len(items):
        raise SendError("each draft may appear only once in a batch.", code="batch_duplicate_item")
    pairs = dict(items)
    ids = _bounded(list(pairs))
    batch_id = secrets.token_hex(8)
    current = drafts.current_drafts(connection, user_id=user_id, draft_ids=ids)
    results: list[ItemResult] = []
    for draft_id in ids:
        found = current.get(draft_id)
        if found is None:
            results.append(
                ItemResult(
                    id=draft_id,
                    ok=False,
                    code="draft_missing",
                    message="this draft does not exist for this account.",
                )
            )
            continue
        version_no = pairs[draft_id]
        if found.approval is not None and found.current.version_no == version_no:
            results.append(ItemResult(id=draft_id, ok=True, draft_id=draft_id))  # idempotent
            continue
        try:
            drafts.approve(
                connection,
                user_id=user_id,
                draft_id=draft_id,
                version_no=version_no,
                now=now,
                require_sender=settings.gmail_enabled,
                batch_id=batch_id,
            )
        except ResearchInterBridgeError as exc:
            results.append(_failure(draft_id, exc, draft_id=draft_id))
            continue
        results.append(ItemResult(id=draft_id, ok=True, draft_id=draft_id))
    return tuple(results)


def _planned(
    connection: sqlite3.Connection,
    settings: Settings,
    user_id: int,
    draft_id: int,
    when: str,
    moment: datetime,
) -> datetime:
    if when == "recommended":
        return send_timing.recommended_send_at(
            connection, settings, user_id=user_id, draft_id=draft_id, now=moment
        )
    return moment + timedelta(seconds=sends.UNDO_SECONDS)


def preview(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    draft_ids: Sequence[int],
    when: str = "recommended",
    now: datetime | None = None,
) -> Preview:
    """A dry run of :func:`send`: when each draft would go, and what a limit would do.

    Nothing is written.
    """

    moment = now or datetime.now(UTC)
    ids = _bounded(draft_ids)
    limits = plans.limits_for(connection, settings, user_id=user_id)
    current = drafts.current_drafts(connection, user_id=user_id, draft_ids=ids)
    per_day: Counter[str] = Counter()
    per_university_day: Counter[tuple[str, str]] = Counter()
    members = {
        m.id: m
        for m in faculty._load_faculty(
            connection,
            sorted({d.target_id for d in current.values()}),
            now=moment,
            include_publications=False,
        )
    }
    items: list[ItemResult] = []
    for draft_id in ids:
        found = current.get(draft_id)
        if found is None:
            items.append(ItemResult(id=draft_id, ok=False, code="draft_missing"))
            continue
        if found.approval is None:
            items.append(ItemResult(id=draft_id, ok=False, code="send_not_approved"))
            continue
        try:
            suppression.require_not_suppressed(
                connection, user_id=user_id, address=found.current.recipient
            )
            planned = _planned(connection, settings, user_id, draft_id, when, moment)
        except ResearchInterBridgeError as exc:
            items.append(_failure(draft_id, exc))
            continue
        day = planned.astimezone(UTC).date().isoformat()
        already = sends._count(connection, planned, user_id)
        if already + per_day[day] >= limits.user_daily:
            items.append(
                ItemResult(
                    id=draft_id,
                    ok=False,
                    code="send_limit_day",
                    message=f"over your plan's limit of {limits.user_daily} on {day}.",
                    send_after=planned.isoformat(),
                )
            )
            continue
        per_day[day] += 1
        member = members.get(found.target_id)
        key = sendpolicy.normalise_university(member.institution if member else None)
        if key is not None:
            per_university_day[(key, day)] += 1
            if per_university_day[(key, day)] > sendpolicy.UNIVERSITY_DAILY_CAP:
                items.append(
                    ItemResult(
                        id=draft_id,
                        ok=True,
                        code="university_cap",
                        message="held to the next working day by the 5-per-university limit.",
                        send_after=planned.isoformat(),
                    )
                )
                continue
        items.append(ItemResult(id=draft_id, ok=True, send_after=planned.isoformat()))
    summary = Counter(
        "scheduled" if i.ok and i.code is None else (i.code or "failed") for i in items
    )
    return Preview(items=tuple(items), summary=dict(summary))


def send(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    draft_ids: Sequence[int],
    when: str = "recommended",
    now: datetime | None = None,
) -> tuple[ItemResult, ...]:
    """Queue each approved draft (at its recommended slot, or now with the undo window)."""

    moment = now or datetime.now(UTC)
    limits = plans.limits_for(connection, settings, user_id=user_id, promote=True)
    results: list[ItemResult] = []
    for draft_id in _bounded(draft_ids):
        try:
            send_at = (
                _planned(connection, settings, user_id, draft_id, when, moment)
                if when == "recommended"
                else None
            )
            queued = sends.queue(
                connection,
                user_id=user_id,
                draft_id=draft_id,
                now=moment,
                limits=limits,
                send_at=send_at,
            )
        except ResearchInterBridgeError as exc:
            results.append(_failure(draft_id, exc, draft_id=draft_id))
            continue
        results.append(
            ItemResult(
                id=draft_id,
                ok=True,
                draft_id=draft_id,
                send_id=queued.id,
                send_after=queued.send_after,
            )
        )
    return tuple(results)
