"""The suppression list: addresses that must never be emailed again (Phase 10i, task.md §14.3).

Two scopes:

* **Per student** (``suppressed_addresses``): a manual opt-out, or a
  rejection or "not interested" reply (classified in Phase 11). It blocks only
  that student, is included in their export, and is deleted with their
  account.
* **Global** (``global_suppressions``): a hard bounce (the address does not
  exist) or a complaint, and, if the Owner confirms it, a professor's
  explicit "stop / do not contact me". It blocks every student. A row holds
  the address, the reason and a time, and **no student id**.

Rules:

* Addresses are normalised (trimmed, lowercased) and matched exactly.
* A lookup is a single indexed query across both scopes.
* Suppression is permanent, with one exception: a student may remove their
  **own manual opt-out** (QA n1 on #69). Rejections, "not interested" and
  every global entry stay forever. While present, an entry is blocked at
  lint, queue and claim (``recipient_suppressed``).
* Audit events carry the reason and a SHA-256 of the address, never the
  address itself.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
from dataclasses import dataclass

from . import db
from .errors import SendError

STUDENT_REASONS = ("opt_out", "rejection", "not_interested", "stop")
GLOBAL_REASONS = ("hard_bounce", "complaint", "stop")
_ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True, slots=True)
class Entry:
    address: str
    reason: str
    scope: str  # 'student' or 'global'
    created_at: str


def normalise(address: str) -> str:
    value = address.strip().lower()
    if not _ADDRESS.match(value) or len(value) > 254:
        raise SendError("that is not an email address.", code="invalid_suppression")
    return value


def digest(address: str) -> str:
    return hashlib.sha256(address.encode("utf-8")).hexdigest()


def reason_for(connection: sqlite3.Connection, *, user_id: int, address: str | None) -> str | None:
    """Why this address is suppressed for this student, or ``None`` (one indexed query)."""

    if not address:
        return None
    value = address.strip().lower()
    row = connection.execute(
        "SELECT reason FROM suppressed_addresses WHERE user_id = ? AND address = ? "
        "UNION ALL SELECT reason FROM global_suppressions WHERE address = ? LIMIT 1",
        (user_id, value, value),
    ).fetchone()
    return None if row is None else str(row[0])


def require_not_suppressed(
    connection: sqlite3.Connection, *, user_id: int, address: str | None
) -> None:
    if reason_for(connection, user_id=user_id, address=address) is not None:
        raise SendError(
            "this address is on the do-not-contact list and can never be emailed again.",
            code="recipient_suppressed",
        )


def add(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    address: str,
    reason: str = "opt_out",
    actor: str | None = None,
    source: str = "manual",
    reply_id: int | None = None,
    own_transaction: bool = True,
) -> Entry:
    """Suppress an address for one student (idempotent; the first reason is kept).

    ``source='classifier'`` with ``reply_id`` marks an entry created from a
    classified reply, so that "Change class" can remove exactly it (QA B3 on #74).
    An existing entry, manual or not, is never overwritten.
    """

    if reason not in STUDENT_REASONS:
        raise SendError(
            f"reason must be one of {', '.join(STUDENT_REASONS)}.", code="invalid_suppression"
        )
    value = normalise(address)
    stamp = db.utc_now()
    with db.transaction(connection) if own_transaction else contextlib.nullcontext():
        connection.execute(
            "INSERT INTO suppressed_addresses (user_id, address, reason, created_at, source, "
            "reply_id) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, address) DO NOTHING",
            (user_id, value, reason, stamp, source, reply_id),
        )
        db.record_audit_event(
            connection,
            actor=actor or f"user:{user_id}",
            user_id=user_id,  # also when the classifier (actor 'system') adds it
            action="suppression.added",
            outcome="success",
            target_type="suppression",
            target_id=digest(value)[:16],
            metadata={
                "reason": reason,
                "scope": "student",
                "source": source,
                "address_sha256": digest(value),
            },
        )
        row = connection.execute(
            "SELECT reason, created_at FROM suppressed_addresses WHERE user_id = ? AND address = ?",
            (user_id, value),
        ).fetchone()
    return Entry(value, str(row[0]), "student", str(row[1]))


def add_global(
    connection: sqlite3.Connection,
    *,
    address: str,
    reason: str,
    actor: str = "system",
    own_transaction: bool = True,
) -> Entry:
    """Suppress an address for every student. No student id is stored."""

    if reason not in GLOBAL_REASONS:
        raise SendError(
            f"reason must be one of {', '.join(GLOBAL_REASONS)}.", code="invalid_suppression"
        )
    value = normalise(address)
    stamp = db.utc_now()
    with db.transaction(connection) if own_transaction else contextlib.nullcontext():
        connection.execute(
            "INSERT INTO global_suppressions (address, reason, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT (address) DO NOTHING",
            (value, reason, stamp),
        )
        db.record_audit_event(
            connection,
            actor=actor,
            action="suppression.added",
            outcome="success",
            target_type="suppression",
            target_id=digest(value)[:16],
            metadata={"reason": reason, "scope": "global", "address_sha256": digest(value)},
        )
        row = connection.execute(
            "SELECT reason, created_at FROM global_suppressions WHERE address = ?", (value,)
        ).fetchone()
    return Entry(value, str(row[0]), "global", str(row[1]))


def remove_opt_out(connection: sqlite3.Connection, *, user_id: int, address: str) -> None:
    """Remove the student's own manual opt-out (audited, hashed). Nothing else can be removed."""

    value = normalise(address)
    with db.transaction(connection):
        row = connection.execute(
            "SELECT reason FROM suppressed_addresses WHERE user_id = ? AND address = ?",
            (user_id, value),
        ).fetchone()
        if row is None:
            raise SendError("that address is not on your list.", code="suppression_missing")
        if str(row[0]) != "opt_out":
            raise SendError(
                "this entry came from the professor's reply and is permanent.",
                code="suppression_permanent",
            )
        connection.execute(
            "DELETE FROM suppressed_addresses WHERE user_id = ? AND address = ?", (user_id, value)
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="suppression.removed",
            outcome="success",
            target_type="suppression",
            target_id=digest(value)[:16],
            metadata={"reason": "opt_out", "scope": "student", "address_sha256": digest(value)},
        )


def entries(connection: sqlite3.Connection, *, user_id: int) -> tuple[Entry, ...]:
    """The student's own list. Global entries are not listed, only enforced."""

    return tuple(
        Entry(str(row[0]), str(row[1]), "student", str(row[2]))
        for row in connection.execute(
            "SELECT address, reason, created_at FROM suppressed_addresses WHERE user_id = ? "
            "ORDER BY created_at, address",
            (user_id,),
        )
    )


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, str]]:
    return [
        {"address": e.address, "reason": e.reason, "created_at": e.created_at}
        for e in entries(connection, user_id=user_id)
    ]
