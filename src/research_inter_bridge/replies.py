"""Classified replies (Phase 11, ADR-031): storage and export.

A reply row holds ids, the class, the confidence, the rule ids and the
canonical phrases from our rule table. Never a body, an attachment or other
recipients' addresses. Rows cascade with the account, and the worker deletes
them 12 months after the send (11b).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from . import db, suppression
from .classifier import THRESHOLDS, Classification
from .errors import SendError

CLASSES = (
    "positive",
    "meeting",
    "documents",
    "neutral",
    "rejection",
    "out_of_office",
    "bounce",
    "stop",
    "needs_review",
)


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, object]]:
    """Class, confidence, rules and phrases per reply: no message content."""

    return [
        {
            "send_id": None if row["send_id"] is None else int(row["send_id"]),
            "class": str(row["class"]),
            "confidence": float(row["confidence"]),
            "rules": json.loads(row["rules_json"]),
            "evidence": json.loads(row["evidence_json"]),
            "received_at": str(row["received_at"]),
            "reviewed": bool(row["reviewed"]),
        }
        for row in connection.execute(
            "SELECT * FROM email_replies WHERE user_id = ? ORDER BY received_at, id", (user_id,)
        )
    ]


#: Classes that are not a reply for follow-up purposes (ADR-031).
NOT_A_REPLY = frozenset({"out_of_office"})


@dataclass(frozen=True, slots=True)
class Reply:
    id: int
    send_id: int | None
    cls: str
    confidence: float
    rules: tuple[str, ...]
    evidence: tuple[str, ...]
    bounce_status: str | None
    received_at: str
    reviewed: bool


def _recipient(connection: sqlite3.Connection, send_id: int) -> str | None:
    row = connection.execute(
        "SELECT v.recipient FROM email_sends AS s JOIN draft_versions AS v "
        "ON v.draft_id = s.draft_id AND v.version_no = s.version_no WHERE s.id = ?",
        (send_id,),
    ).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def apply_effects(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    reply_id: int,
    send_id: int | None,
    result: Classification,
    own_transaction: bool = True,
) -> None:
    """Suppressions from a classified reply.

    With ``own_transaction=False`` the caller's transaction is used, so the reply
    row and its effects commit together (QA n1 on #77).

    * A global hard bounce (5.1.x) suppresses the address for everyone.
    * A stop or rejection at or above its threshold suppresses it for this
      student only (ADR-030), recorded with source='classifier' and the
      reply id, so that "Change class" can reverse exactly it.
    * Anything else, and needs_review, has no effect.
    """

    if send_id is None:
        return
    address = _recipient(connection, send_id)
    if not address:
        return
    if result.cls == "bounce" and result.bounce_kind == "global":
        # Only when the report's Final-Recipient (the address that actually
        # failed) is this send's recipient. In a forward or alias, the
        # Original-Recipient is the professor's working address, so it never
        # counts (QA B1 and follow-up on #77).
        if address.strip().lower() in result.bounce_recipients:
            suppression.add_global(
                connection, address=address, reason="hard_bounce", own_transaction=own_transaction
            )
        return
    if result.cls in ("stop", "rejection") and result.confidence >= THRESHOLDS[result.cls]:
        suppression.add(
            connection,
            user_id=user_id,
            address=address,
            reason=result.cls,
            actor="system",
            source="classifier",
            reply_id=reply_id,
            own_transaction=own_transaction,
        )


def change_class(
    connection: sqlite3.Connection, *, user_id: int, reply_id: int, new_class: str
) -> Reply:
    """The student's correction. Classifier-created suppressions for this reply are
    removed. If the new class is stop or rejection, the student's choice applies.
    Global bounce entries and manual opt-outs are never touched (QA B3 on #74)."""

    if new_class not in CLASSES or new_class in ("bounce", "needs_review"):
        raise SendError("choose one of the reply types.", code="invalid_reply_class")
    row = connection.execute(
        "SELECT * FROM email_replies WHERE id = ? AND user_id = ?", (reply_id, user_id)
    ).fetchone()
    if row is None:
        raise SendError("that reply was not found.", code="reply_missing")
    if str(row["class"]) == "bounce":
        raise SendError(
            "delivery reports come from the mail system and cannot be reclassified.",
            code="reply_is_bounce",
        )
    with db.transaction(connection):
        connection.execute(
            "DELETE FROM suppressed_addresses WHERE user_id = ? AND reply_id = ? "
            "AND source = 'classifier'",
            (user_id, reply_id),
        )
        connection.execute(
            "UPDATE email_replies SET class = ?, reviewed = 1 WHERE id = ?", (new_class, reply_id)
        )
        db.record_audit_event(
            connection,
            actor=f"user:{user_id}",
            action="reply.reclassified",
            outcome="success",
            target_type="email_reply",
            target_id=str(reply_id),
            metadata={"from": str(row["class"]), "to": new_class},
        )
    if new_class in ("stop", "rejection"):
        apply_effects(
            connection,
            user_id=user_id,
            reply_id=reply_id,
            send_id=None if row["send_id"] is None else int(row["send_id"]),
            result=Classification(cls=new_class, confidence=1.0),
        )
    return get(connection, user_id=user_id, reply_id=reply_id)


def _row(row: sqlite3.Row) -> Reply:
    return Reply(
        id=int(row["id"]),
        send_id=None if row["send_id"] is None else int(row["send_id"]),
        cls=str(row["class"]),
        confidence=float(row["confidence"]),
        rules=tuple(json.loads(row["rules_json"])),
        evidence=tuple(json.loads(row["evidence_json"])),
        bounce_status=None if row["bounce_status"] is None else str(row["bounce_status"]),
        received_at=str(row["received_at"]),
        reviewed=bool(row["reviewed"]),
    )


def get(connection: sqlite3.Connection, *, user_id: int, reply_id: int) -> Reply:
    row = connection.execute(
        "SELECT * FROM email_replies WHERE id = ? AND user_id = ?", (reply_id, user_id)
    ).fetchone()
    if row is None:
        raise SendError("that reply was not found.", code="reply_missing")
    return _row(row)


def for_user(connection: sqlite3.Connection, *, user_id: int) -> tuple[Reply, ...]:
    return tuple(
        _row(row)
        for row in connection.execute(
            "SELECT * FROM email_replies WHERE user_id = ? ORDER BY received_at DESC, id DESC",
            (user_id,),
        )
    )
