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
            "UPDATE email_replies SET class = ?, reviewed = 1, rules_json = '[\"manual\"]', "
            "evidence_json = '[]' WHERE id = ?",
            (new_class, reply_id),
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


#: The Replies screen shows the newest replies; older ones stay in the export.
MAX_LISTED = 200


def listing(connection: sqlite3.Connection, *, user_id: int) -> tuple[ReplyItem, ...]:
    """The newest replies with their draft and professor name, in two batched queries."""

    return _items(connection, user_id, "", (), MAX_LISTED)


def _items(
    connection: sqlite3.Connection,
    user_id: int,
    where: str,
    params: tuple[object, ...],
    limit: int,
) -> tuple[ReplyItem, ...]:
    rows = connection.execute(
        "SELECT r.*, s.draft_id, d.target_id FROM email_replies AS r "  # noqa: S608
        "LEFT JOIN email_sends AS s ON s.id = r.send_id "
        "LEFT JOIN email_drafts AS d ON d.id = s.draft_id "
        f"WHERE r.user_id = ? {where} ORDER BY r.received_at DESC, r.id DESC LIMIT ?",
        (user_id, *params, limit),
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
    connection: sqlite3.Connection, reply_id: int, account_id: int | None = None
) -> tuple[str | None, tuple[str, ...], str | None]:
    """(In-Reply-To, References, Gmail thread id) for a response to a reply.

    * In-Reply-To is the professor's Message-ID when it is a well-formed id (QA n2
      on #79); otherwise ours.
    * References carries ours and theirs.
    * The Gmail thread id is per mailbox, so it is used only when the response
      goes from the account that received the reply (QA B6 on #78/#79).
    """

    from .mime import _MESSAGE_ID_RE  # noqa: PLC0415 - avoid an import cycle

    row = connection.execute(
        "SELECT r.rfc_message_id, r.gmail_thread_id, r.account_id, s.rfc_message_id AS ours, "
        "s.message_id FROM email_replies AS r LEFT JOIN email_sends AS s ON s.id = r.send_id "
        "WHERE r.id = ?",
        (reply_id,),
    ).fetchone()
    if row is None:
        return None, (), None

    def valid(value: object) -> str | None:
        # mime refuses ids over 200 characters too (QA p1 on #79).
        text = str(value) if value else ""
        return text if text and len(text) <= MAX_ID_LENGTH and _MESSAGE_ID_RE.match(text) else None

    ours = valid(row["ours"]) or valid(row["message_id"])
    theirs = valid(row["rfc_message_id"])
    in_reply_to = theirs or ours
    references = tuple(x for x in (ours, theirs) if x)
    same_mailbox = account_id is not None and row["account_id"] == account_id
    thread = str(row["gmail_thread_id"]) if row["gmail_thread_id"] and same_mailbox else None
    return in_reply_to, references, thread


#: The longest Message-ID mime accepts in a header.
MAX_ID_LENGTH = 200


def replaces_unapproved_response(
    connection: sqlite3.Connection, *, user_id: int, reply_id: int
) -> bool:
    """True when preparing this response would set aside an unapproved response to
    another reply (QA p2 on #79). The old text stays in the draft's history."""

    from . import drafts  # noqa: PLC0415 - avoid an import cycle

    row = connection.execute(
        "SELECT s.draft_id FROM email_replies AS r JOIN email_sends AS s ON s.id = r.send_id "
        "WHERE r.id = ? AND r.user_id = ?",
        (reply_id, user_id),
    ).fetchone()
    if row is None:
        return False
    current = drafts.get_draft(connection, user_id=user_id, draft_id=int(row["draft_id"]))
    answered = current.current.reply_to_reply_id
    return answered is not None and answered != reply_id and current.approval is None


#: Left in a meeting response until the student writes the time; lint blocks it.
MEETING_PLACEHOLDER = "[write the time that suits you, or ask for one]"


def _response_body(
    cls: str, salutation: str, student: str, cv_attached: bool
) -> tuple[str, list[str]]:
    """A short, honest template. Nothing about the professor's reply is assumed:
    no time is accepted (QA B1) and no attachment is claimed unless one is there (QA B2)."""

    opening = f"{salutation}\n\nThank you very much for your reply."
    if cls == "meeting":
        middle = f"I would be glad to meet. {MEETING_PLACEHOLDER}"
        flags = ["Write the meeting time before approving; check it against the professor's email."]
    elif cls == "documents":
        middle = (
            "I have attached my CV, and I will send any other documents you need."
            if cv_attached
            else "I will send the documents you need."
        )
        flags = [
            "Check which documents the professor asked for. Only a CV can be attached here; "
            "send transcripts or letters from Gmail if they were requested."
        ]
        if not cv_attached:
            flags.append("No CV is available to attach: prepare one on the CV page first.")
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
    automatically (task.md §3.12). It never replaces the student's work (QA B5): if
    the current version already answers this reply it is returned as it is, and if
    the draft is approved or has a send waiting, it is refused.
    """

    from . import drafts, profiles  # noqa: PLC0415 - avoid an import cycle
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
    draft_id = int(row["draft_id"])
    current = drafts.get_draft(connection, user_id=user_id, draft_id=draft_id)
    if current.current.reply_to_reply_id == reply_id:
        return current  # already prepared: keep the student's edits
    waiting = connection.execute(
        "SELECT 1 FROM email_sends WHERE draft_id = ? AND status IN "
        "('queued', 'sending', 'paused') LIMIT 1",
        (draft_id,),
    ).fetchone()
    # An approval already used by a send is history; an unused one is the
    # student's pending decision and must not be replaced (QA B5 on #79).
    unused_approval = current.approval is not None and (
        connection.execute(
            "SELECT 1 FROM email_sends WHERE draft_id = ? AND version_no = ? LIMIT 1",
            (draft_id, current.current.version_no),
        ).fetchone()
        is None
    )
    if unused_approval or waiting is not None:
        raise SendError(
            "this draft is approved or has an email waiting to be sent; withdraw or undo it "
            "before preparing a response.",
            code="reply_response_conflict",
        )
    subject = str(row["subject"])
    subject = subject if subject.startswith("Re: ") else f"Re: {subject}"
    if len(subject) > 200:
        raise SendError("the subject would be too long for a reply.", code="reply_subject_too_long")
    member = faculty_service.get_faculty(connection, int(row["target_id"]))
    profile = profiles.load_profile(connection, user_id)
    attachment = None
    if reply.cls == "documents":
        # This professor's tailored version, else the original (QA B3: never a CV
        # approved for someone else).
        found = drafts._attachment(connection, user_id, int(row["target_id"]), None)
        attachment = found.id if found is not None else None
    body, flags = _response_body(
        reply.cls,
        drafts.salutation_for(member),
        drafts.signature_name(profile),
        attachment is not None,
    )
    draft = drafts._store(
        connection,
        user_id=user_id,
        faculty_id=int(row["target_id"]),
        source="generated",
        subject=subject,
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


def item(connection: sqlite3.Connection, *, user_id: int, reply_id: int) -> ReplyItem:
    """One reply for the screen, in a single-row query (QA n4)."""

    found = _items(connection, user_id, "AND r.id = ?", (reply_id,), 1)
    if not found:
        raise SendError("that reply was not found.", code="reply_missing")
    return found[0]


def mark_reviewed(connection: sqlite3.Connection, *, user_id: int, reply_id: int) -> Reply:
    get(connection, user_id=user_id, reply_id=reply_id)
    with db.transaction(connection):
        connection.execute(
            "UPDATE email_replies SET reviewed = 1 WHERE id = ? AND user_id = ?",
            (reply_id, user_id),
        )
    return get(connection, user_id=user_id, reply_id=reply_id)
