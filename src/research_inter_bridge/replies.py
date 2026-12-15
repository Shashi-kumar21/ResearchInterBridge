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


#: Classes the student may answer with a prepared response draft.
ANSWERABLE = ("positive", "meeting", "documents")


@dataclass(frozen=True, slots=True)
class ReplyItem:
    """A reply as the Replies screen shows it: no message content, ever."""

    reply: Reply
    draft_id: int | None
    professor: str
    return_date: str | None


def listing(connection: sqlite3.Connection, *, user_id: int) -> tuple[ReplyItem, ...]:
    """Every reply with its draft and professor name, in two batched queries."""

    rows = connection.execute(
        "SELECT r.*, s.draft_id, d.target_id FROM email_replies AS r "
        "LEFT JOIN email_sends AS s ON s.id = r.send_id "
        "LEFT JOIN email_drafts AS d ON d.id = s.draft_id "
        "WHERE r.user_id = ? ORDER BY r.received_at DESC, r.id DESC",
        (user_id,),
    ).fetchall()
    ids = sorted({int(r["target_id"]) for r in rows if r["target_id"] is not None})
    names: dict[int, str] = {}
    if ids:
        marks = ", ".join("?" for _ in ids)
        for row in connection.execute(
            f"SELECT id, full_name FROM faculty_members WHERE id IN ({marks})",  # noqa: S608
            ids,
        ):
            names[int(row[0])] = str(row[1])
    return tuple(
        ReplyItem(
            reply=_row(row),
            draft_id=None if row["draft_id"] is None else int(row["draft_id"]),
            professor=names.get(int(row["target_id"]), "a professor no longer in the cache")
            if row["target_id"] is not None
            else "unknown",
            return_date=row["return_date"],
        )
        for row in rows
    )


def thread_for(
    connection: sqlite3.Connection, reply_id: int
) -> tuple[str | None, tuple[str, ...], str | None]:
    """(In-Reply-To, References, Gmail thread id) for a response to a reply.

    In-Reply-To is the professor's Message-ID when known; References also carries
    our original Message-ID, so the response threads in every mail client.
    """

    row = connection.execute(
        "SELECT r.rfc_message_id, r.gmail_thread_id, s.rfc_message_id AS ours, s.message_id "
        "FROM email_replies AS r LEFT JOIN email_sends AS s ON s.id = r.send_id WHERE r.id = ?",
        (reply_id,),
    ).fetchone()
    if row is None:
        return None, (), None
    ours = row["ours"] or row["message_id"]
    theirs = row["rfc_message_id"]
    in_reply_to = theirs or ours
    references = tuple(x for x in (ours, theirs) if x)
    return (
        (str(in_reply_to) if in_reply_to else None),
        tuple(str(x) for x in references),
        (str(row["gmail_thread_id"]) if row["gmail_thread_id"] else None),
    )


def _response_body(cls: str, professor: str, student: str) -> tuple[str, list[str]]:
    """A short, honest template; nothing about the professor's reply is invented."""

    opening = f"Dear Professor {professor},\n\nThank you very much for your reply."
    if cls == "meeting":
        middle = (
            "I would be glad to meet. The time you suggested works for me; if it does not "
            "suit any longer, I am happy to adapt to your schedule."
        )
        flags = ["Check the date and time against the professor's email before approving."]
    elif cls == "documents":
        middle = "As requested, I have attached my CV. I will send any other documents you need."
        flags = [
            "Check which documents the professor asked for. Only your CV can be attached here; "
            "send transcripts or letters from Gmail if they were requested."
        ]
    else:
        middle = (
            "I would be glad to discuss a possible internship in your group. Please let me "
            "know what would be the best next step."
        )
        flags = []
    return f"{opening} {middle}\n\nBest regards,\n{student}", flags


def response_draft(connection: sqlite3.Connection, *, user_id: int, reply_id: int):  # type: ignore[no-untyped-def]
    """Prepare a response to a positive, meeting or document-request reply.

    It is a new version of the same draft, needs fresh approval, and is never sent
    automatically (task.md §3.12).
    """

    from . import cv, drafts, profiles  # noqa: PLC0415 - avoid an import cycle
    from . import faculty as faculty_service  # noqa: PLC0415

    reply = get(connection, user_id=user_id, reply_id=reply_id)
    if reply.cls not in ANSWERABLE:
        raise SendError(
            "a response can be prepared for positive, meeting and document replies.",
            code="reply_not_answerable",
        )
    row = connection.execute(
        "SELECT s.draft_id, s.sender_account_id, d.target_id, v.subject, v.recipient "
        "FROM email_sends AS s JOIN email_drafts AS d ON d.id = s.draft_id "
        "JOIN draft_versions AS v ON v.draft_id = s.draft_id AND v.version_no = s.version_no "
        "WHERE s.id = ? AND s.user_id = ?",
        (reply.send_id, user_id),
    ).fetchone()
    if row is None:
        raise SendError("the original email is no longer available.", code="reply_missing")
    member = faculty_service.get_faculty(connection, int(row["target_id"]))
    student = profiles.load_profile(connection, user_id).full_name.strip()
    body, flags = _response_body(reply.cls, member.full_name, student)
    attachment = None
    if reply.cls == "documents":
        approved = [v for v in cv.list_versions(connection, user_id=user_id) if v.approved_at]
        attachment = max(approved, key=lambda v: v.approved_at or "").id if approved else None
        if attachment is None:
            flags.append("No approved CV yet: approve one on the CV page to attach it.")
    draft = drafts._store(
        connection,
        user_id=user_id,
        faculty_id=int(row["target_id"]),
        source="generated",
        subject=f"Re: {row['subject']}",
        body=body,
        recipient=str(row["recipient"]) if row["recipient"] else None,
        cv_version_id=attachment,
        evidence=[],
        flags=flags,
        sender_account_id=None
        if row["sender_account_id"] is None
        else int(row["sender_account_id"]),
        reply_to_reply_id=reply_id,
    )
    with db.transaction(connection):
        connection.execute("UPDATE email_replies SET reviewed = 1 WHERE id = ?", (reply_id,))
    return draft


def mark_reviewed(connection: sqlite3.Connection, *, user_id: int, reply_id: int) -> Reply:
    get(connection, user_id=user_id, reply_id=reply_id)
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_replies SET reviewed = 1 WHERE id = ? AND user_id = ?",
            (reply_id, user_id),
        )
    return get(connection, user_id=user_id, reply_id=reply_id)
