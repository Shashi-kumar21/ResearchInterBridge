"""A student's sending health, from real signals (Phase 11f, ADR-029, ADR-031).

What is measured:

* **First-contact emails only.** Follow-ups and responses go to an address that
  has already had mail from this student; counting them would inflate the
  volume and dilute the bounce rate. They are excluded from every count here,
  both the minimum volume and the bounce window.
* **Hard bounces** over the newest :data:`WINDOW` settled first-contact sends.
  A bounce is hard unless its status code is temporary (4.x.x); a report with no
  readable code counts as hard.
* **Stop requests** received in the last :data:`STOP_WINDOW`.
* **Complaints** (spam reports) are not visible through the Gmail API, so they
  are reported as ``None``, never as zero.

A signal is only as good as the reply tracking behind it. Every email in the
bounce window must have been covered by a full reply check (the same rule as
follow-ups, :func:`followups.coverage_reason`); otherwise the result is
"signals missing", which is never healthy.

Sends from the last :data:`SETTLE` are left out, so a bounce still on its way
cannot be missed; so are sends older than the 12-month reply retention, whose
bounces may have been swept (QA H3 on #80).

A stop counts as the classifier first saw it (``original_class``). A stop the
student corrected is ``recent_stop_corrected``: it blocks promotion and takes
an automatic one back, like a stop (QA D1 on #81). A reply the classifier was
unsure of, with no stop, is ``reply_unclear``: it blocks promotion only.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import followups, reply_check

#: Thresholds for automatic promotion (reviewed by QA, Phase 11f).
MIN_AGE = timedelta(days=14)
MIN_SENT = 20
WINDOW = 50
MAX_HARD_BOUNCE_RATE = 0.05
STOP_WINDOW = timedelta(days=30)
SETTLE = timedelta(days=2)

#: Everything here reads email_sends alone: what a send was is stored on it
#: (QA H2 on #80), so draft edits and version pruning change nothing.
_FIRST_CONTACT = (
    "s.user_id = ? AND s.status = 'sent' AND s.claimed_at IS NOT NULL AND s.kind = 'first'"
)


@dataclass(frozen=True)
class Health:
    sent: int
    first_sent_at: str | None
    window: int
    hard_bounces: int
    hard_bounce_rate: float | None
    stops_recent: int
    #: Replies the classifier was unsure of, or a stop the student corrected,
    #: in the stop window. Not counted as healthy (QA H1 on #80).
    unclear_recent: int
    #: Not visible through the Gmail API: always None.
    complaints: int | None
    #: Emails in the window that reply tracking did not fully cover.
    uncovered: int
    #: Why the student is not (yet) eligible; empty when eligible.
    reasons: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return not self.reasons


def measure(
    connection: sqlite3.Connection, *, user_id: int, now: datetime, stop_early: bool = False
) -> Health:
    """The signals. ``stop_early`` (the promotion path) returns as soon as age or
    volume rules the student out, skipping the rest (QA q1 on #80)."""

    row = connection.execute(
        f"SELECT COUNT(*), MIN(s.claimed_at) FROM email_sends AS s WHERE {_FIRST_CONTACT}",  # noqa: S608
        (user_id,),
    ).fetchone()
    sent, first = int(row[0]), row[1]
    reasons: list[str] = []
    if first is None or datetime.fromisoformat(str(first)) > now - MIN_AGE:
        reasons.append("too_new")
    if sent < MIN_SENT:
        reasons.append("too_few_sent")
    if stop_early and reasons:
        return _health(sent, first, [], 0, 0, 0, 0, reasons)

    # The window: settled sends whose replies the 12-month sweep has not removed
    # (QA H3 on #80), newest first.
    newest = (now - SETTLE).isoformat()
    oldest = (now - reply_check.RETENTION + SETTLE).isoformat()
    fresh = (now - followups.FRESH_CHECK).isoformat()
    window = connection.execute(
        "SELECT s.id, ("
        # Covered: the same rule as followups.coverage_reason, in one join.
        "a.id IS NOT NULL AND a.reply_tracking = 1 AND a.tracking_since IS NOT NULL "
        "AND a.tracking_since <= s.claimed_at AND a.needs_reauth = 0 "
        "AND a.reply_ok_at IS NOT NULL AND a.reply_ok_at >= ?) AS covered "
        "FROM email_sends AS s LEFT JOIN connected_email_accounts AS a "
        f"ON a.id = s.sender_account_id WHERE {_FIRST_CONTACT} "  # noqa: S608
        "AND s.claimed_at <= ? AND s.claimed_at >= ? "
        "ORDER BY s.claimed_at DESC, s.id DESC LIMIT ?",
        (fresh, user_id, newest, oldest, WINDOW),
    ).fetchall()
    ids = [int(r[0]) for r in window]
    uncovered = sum(1 for r in window if not r[1])
    hard = 0
    if ids:
        marks = ", ".join("?" for _ in ids)
        hard = int(
            connection.execute(
                "SELECT COUNT(DISTINCT send_id) FROM email_replies "  # noqa: S608
                f"WHERE user_id = ? AND send_id IN ({marks}) AND class = 'bounce' "
                "AND (bounce_status IS NULL OR bounce_status NOT LIKE '4.%')",
                (user_id, *ids),
            ).fetchone()[0]
        )
    # Stops as the classifier first saw them: a correction by the student does
    # not clear their record (QA H1 on #80, D1 on #81). A stop the student
    # relabelled is its own reason; an unsure reply with no stop is unclear.
    recent = connection.execute(
        "SELECT "
        "SUM(class = 'stop'), "
        "SUM(class <> 'stop' AND original_class = 'stop'), "
        "SUM(class <> 'stop' AND COALESCE(original_class, class) <> 'stop' "
        "AND (COALESCE(original_class, class) = 'needs_review' OR class = 'needs_review')) "
        "FROM email_replies WHERE user_id = ? AND received_at >= ?",
        (user_id, (now - STOP_WINDOW).isoformat()),
    ).fetchone()
    stops, corrected, unclear = (int(value or 0) for value in recent)

    if len(ids) < MIN_SENT and "too_few_sent" not in reasons:
        reasons.append("too_few_sent")
    if uncovered:
        reasons.append("signals_missing")
    if ids and hard / len(ids) > MAX_HARD_BOUNCE_RATE:
        reasons.append("bounce_rate")
    if stops:
        reasons.append("recent_stop")
    if corrected:
        reasons.append("recent_stop_corrected")
    if unclear:
        reasons.append("reply_unclear")
    return _health(sent, first, ids, hard, stops, unclear, uncovered, reasons)


def _health(
    sent: int,
    first: object,
    ids: list[int],
    hard: int,
    stops: int,
    unclear: int,
    uncovered: int,
    reasons: list[str],
) -> Health:
    return Health(
        sent=sent,
        first_sent_at=None if first is None else str(first),
        window=len(ids),
        hard_bounces=hard,
        hard_bounce_rate=hard / len(ids) if ids else None,
        stops_recent=stops,
        unclear_recent=unclear,
        complaints=None,
        uncovered=uncovered,
        reasons=tuple(reasons),
    )
