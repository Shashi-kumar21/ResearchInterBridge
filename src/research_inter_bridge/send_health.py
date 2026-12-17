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
cannot be missed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import followups

#: Thresholds for automatic promotion (reviewed by QA, Phase 11f).
MIN_AGE = timedelta(days=14)
MIN_SENT = 20
WINDOW = 50
MAX_HARD_BOUNCE_RATE = 0.05
STOP_WINDOW = timedelta(days=30)
SETTLE = timedelta(days=2)

_FIRST_CONTACT = (
    "s.user_id = ? AND s.status = 'sent' AND s.claimed_at IS NOT NULL "
    "AND s.follow_up_of_send_id IS NULL AND v.follow_up_of_send_id IS NULL "
    "AND v.reply_to_reply_id IS NULL"
)
_FROM = (
    "FROM email_sends AS s JOIN draft_versions AS v "
    "ON v.draft_id = s.draft_id AND v.version_no = s.version_no"
)


@dataclass(frozen=True)
class Health:
    sent: int
    first_sent_at: str | None
    window: int
    hard_bounces: int
    hard_bounce_rate: float | None
    stops_recent: int
    #: Not visible through the Gmail API: always None.
    complaints: int | None
    #: Emails in the window that reply tracking did not fully cover.
    uncovered: int
    #: Why the student is not (yet) eligible; empty when eligible.
    reasons: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return not self.reasons


def measure(connection: sqlite3.Connection, *, user_id: int, now: datetime) -> Health:
    settled = (now - SETTLE).isoformat()
    row = connection.execute(
        f"SELECT COUNT(*), MIN(s.claimed_at) {_FROM} WHERE {_FIRST_CONTACT}",  # noqa: S608
        (user_id,),
    ).fetchone()
    sent, first = int(row[0]), row[1]
    window = [
        int(r[0])
        for r in connection.execute(
            f"SELECT s.id {_FROM} WHERE {_FIRST_CONTACT} AND s.claimed_at <= ? "  # noqa: S608
            "ORDER BY s.claimed_at DESC, s.id DESC LIMIT ?",
            (user_id, settled, WINDOW),
        )
    ]
    hard = 0
    if window:
        marks = ", ".join("?" for _ in window)
        hard = int(
            connection.execute(
                "SELECT COUNT(DISTINCT send_id) FROM email_replies "  # noqa: S608
                f"WHERE user_id = ? AND send_id IN ({marks}) AND class = 'bounce' "
                "AND (bounce_status IS NULL OR bounce_status NOT LIKE '4.%')",
                (user_id, *window),
            ).fetchone()[0]
        )
    stops = int(
        connection.execute(
            "SELECT COUNT(*) FROM email_replies WHERE user_id = ? AND class = 'stop' "
            "AND received_at >= ?",
            (user_id, (now - STOP_WINDOW).isoformat()),
        ).fetchone()[0]
    )
    uncovered = sum(
        1 for send_id in window if followups.coverage_reason(connection, send_id=send_id, now=now)
    )
    rate = hard / len(window) if window else None

    reasons: list[str] = []
    if first is None or datetime.fromisoformat(str(first)) > now - MIN_AGE:
        reasons.append("too_new")
    if sent < MIN_SENT or len(window) < MIN_SENT:
        reasons.append("too_few_sent")
    if uncovered:
        reasons.append("signals_missing")
    if rate is not None and rate > MAX_HARD_BOUNCE_RATE:
        reasons.append("bounce_rate")
    if stops:
        reasons.append("recent_stop")
    return Health(
        sent=sent,
        first_sent_at=None if first is None else str(first),
        window=len(window),
        hard_bounces=hard,
        hard_bounce_rate=rate,
        stops_recent=stops,
        complaints=None,
        uncovered=uncovered,
        reasons=tuple(reasons),
    )
