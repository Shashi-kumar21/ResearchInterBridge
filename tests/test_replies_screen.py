"""Phase 11e: the replies listing and response drafts (ADR-031)."""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.policy import default
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, drafts, replies, sends
from research_inter_bridge.errors import SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_followups import RFC, sent
from tests.test_gmail_send import FakeGoogle
from tests.test_send_worker import LATER, api, run  # noqa: F401

THEIRS = "<CAprof.reply.id@mail.gmail.com>"


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def stored(
    connection: sqlite3.Connection,
    user: int,
    send_id: int,
    cls: str,
    n: int = 1,
    their_id: str = THEIRS,
) -> int:
    account = connection.execute(
        "SELECT sender_account_id FROM email_sends WHERE id = ?", (send_id,)
    ).fetchone()[0]
    cursor = connection.execute(
        "INSERT INTO email_replies (user_id, send_id, account_id, gmail_message_id, "
        "gmail_thread_id, class, confidence, evidence_json, received_at, created_at, "
        "rfc_message_id) VALUES (?, ?, ?, ?, 'T1', ?, 0.8, ?, ?, ?, ?)",
        (
            user,
            send_id,
            account,
            f"m{n}",
            cls,
            json.dumps(["happy to"]),
            f"2026-12-1{n}T10:00",
            "t",
            their_id,
        ),
    )
    return int(cursor.lastrowid or 0)


def test_the_listing_names_professors_and_holds_no_content(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, send_id = sent(connection, tmp_path, datetime.now(UTC))
    stored(connection, user, send_id, "positive", 1)
    stored(connection, user, send_id, "neutral", 2)

    items = replies.listing(connection, user_id=user)

    assert [(i.reply.cls, i.professor, i.draft_id) for i in items] == [
        ("neutral", "Jane Doe", draft_id),
        ("positive", "Jane Doe", draft_id),
    ]
    assert items[1].reply.evidence == ("happy to",)
    assert replies.listing(connection, user_id=user + 99) == ()


@pytest.mark.parametrize("cls", ["positive", "meeting", "documents"])
def test_a_response_draft_is_prepared_for_approval_only(
    connection: sqlite3.Connection, tmp_path: Path, cls: str
) -> None:
    user, draft_id, send_id = sent(connection, tmp_path, datetime.now(UTC))
    reply_id = stored(connection, user, send_id, cls)

    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)

    version = draft.current
    assert draft.id == draft_id and draft.approval is None
    assert version.reply_to_reply_id == reply_id and version.follow_up_of_send_id is None
    assert version.subject.startswith("Re: Research internship inquiry")
    assert version.body.startswith("Dear Professor Jane Doe,") and version.body.endswith("Asha Rao")
    if cls == "meeting":
        assert replies.MEETING_PLACEHOLDER in version.body
        assert "suggested works" not in version.body  # nothing is assumed (QA B1)
    if cls == "documents":
        assert any("Only a CV" in flag for flag in version.flags)
    assert replies.get(connection, user_id=user, reply_id=reply_id).reviewed
    blocking = [
        f.code
        for f in drafts.lint_draft(connection, user_id=user, draft_id=draft_id, require_sender=True)
        if f.level == "block"
    ]
    assert blocking == (["placeholder_left"] if cls == "meeting" else [])


@pytest.mark.parametrize("cls", ["neutral", "rejection", "stop", "out_of_office", "needs_review"])
def test_no_response_is_offered_for_other_types(
    connection: sqlite3.Connection, tmp_path: Path, cls: str
) -> None:
    user, _, send_id = sent(connection, tmp_path, datetime.now(UTC))
    reply_id = stored(connection, user, send_id, cls)

    with pytest.raises(SendError) as excinfo:
        replies.response_draft(connection, user_id=user, reply_id=reply_id)

    assert excinfo.value.code == "reply_not_answerable"


def test_a_response_is_sent_in_the_thread_replying_to_the_professor(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    base = datetime.now(UTC)
    user, draft_id, send_id = sent(connection, tmp_path, base)
    reply_id = stored(connection, user, send_id, "positive")
    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft_id,
        version_no=draft.current.version_no,
        require_sender=True,
    )
    at = base + timedelta(hours=1)
    sends.queue(connection, user_id=user, draft_id=draft_id, now=at)
    google = FakeGoogle(send=(200, {"id": "g3", "threadId": "T1"}))

    run(connection, tmp_path, at + LATER + timedelta(minutes=5), google)

    body = json.loads(google.calls[-1][1])
    message = message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=default)
    assert body["threadId"] == "T1"
    assert message["In-Reply-To"] == THEIRS
    assert message["References"].split() == [RFC, THEIRS]


def test_reply_routes(api: tuple[TestClient, int]) -> None:  # noqa: F811
    client, draft_id = api
    with db.session(client.app.state.settings.database_path) as connection:  # type: ignore[attr-defined]
        send = connection.execute("SELECT id FROM users").fetchone()
        user = int(send[0])
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
            "status, send_after, created_at, updated_at, gmail_thread_id, claimed_at) "
            "VALUES (?, ?, 1, 'h', '<x@y>', 'sent', 't', 't', 't', 'T1', ?)",
            (user, draft_id, datetime.now(UTC).isoformat()),
        )
        send_id = int(connection.execute("SELECT MAX(id) FROM email_sends").fetchone()[0])
        reply_id = stored(connection, user, send_id, "positive")

    listing = client.get("/api/replies").json()
    assert listing["new_count"] == 1
    item = listing["replies"][0]
    assert (item["professor"], item["reply_class"], item["why"], item["answerable"]) == (
        "Jane Doe",
        "positive",
        ["happy to"],
        True,
    )
    assert "body" not in item and "text" not in item

    health = client.get("/api/sending/health").json()
    assert health["complaints"] is None and health["auto_promotion"] is False
    assert "too_few_sent" in health["reasons"]

    changed = client.put(f"/api/replies/{reply_id}", json={"reply_class": "neutral"})
    assert changed.status_code == 200 and changed.json()["reply_class"] == "neutral"
    assert client.post(f"/api/replies/{reply_id}/response").status_code == 409
    client.put(f"/api/replies/{reply_id}", json={"reply_class": "positive"})
    assert client.get("/api/replies").json()["new_count"] == 0  # reviewed by the change
    assert client.put("/api/replies/999", json={"reply_class": "neutral"}).status_code == 404


# --------------------------------------------------------------------------- #
# QA review of #79
# --------------------------------------------------------------------------- #


def response(connection: sqlite3.Connection, tmp_path: Path, cls: str):  # type: ignore[no-untyped-def]
    user, draft_id, send_id = sent(connection, tmp_path, datetime.now(UTC))
    reply_id = stored(connection, user, send_id, cls)
    return user, draft_id, send_id, reply_id


def test_b1_the_meeting_placeholder_blocks_approval_until_replaced(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, _, reply_id = response(connection, tmp_path, "meeting")
    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)

    with pytest.raises(Exception) as excinfo:
        drafts.approve(
            connection, user_id=user, draft_id=draft_id, version_no=draft.current.version_no
        )
    assert getattr(excinfo.value, "code", None) == "draft_lint_blocked"

    body = draft.current.body.replace(
        replies.MEETING_PLACEHOLDER, "Thursday at 10:00 works for me."
    )
    drafts.edit(
        connection, user_id=user, draft_id=draft_id, subject=draft.current.subject, body=body
    )
    codes = [
        f.code
        for f in drafts.lint_draft(connection, user_id=user, draft_id=draft_id)
        if f.level == "block"
    ]
    assert "placeholder_left" not in codes


def test_b2_b3_documents_attach_only_this_professors_cv_and_never_claim_one(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, _, reply_id = response(connection, tmp_path, "documents")
    original = connection.execute(
        "SELECT id FROM cv_versions WHERE user_id = ? AND kind = 'original'", (user,)
    ).fetchone()[0]
    # A tailored version approved for another professor must never be attached.
    connection.execute(
        "INSERT INTO cv_versions (user_id, document_id, kind, parent_version_id, target_type, "
        "target_id, "
        "sections_json, content_sha256, created_at, approved_at) "
        "SELECT user_id, document_id, 'tailored', id, 'faculty', 9999, sections_json, 'other', "
        "'t', 't' "
        "FROM cv_versions WHERE id = ?",
        (original,),
    )

    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)

    assert draft.current.cv_version_id == original
    assert (
        "I have attached my CV" in draft.current.body and "As requested" not in draft.current.body
    )


def test_b2_no_cv_means_no_attachment_claim(connection: sqlite3.Connection, tmp_path: Path) -> None:
    user, _, _, reply_id = response(connection, tmp_path, "documents")
    connection.execute("DELETE FROM cv_versions WHERE user_id = ?", (user,))

    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)

    assert draft.current.cv_version_id is None
    assert "attached" not in draft.current.body
    assert any("No CV is available" in flag for flag in draft.current.flags)


def test_b4_a_sent_response_is_never_followed_up(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from research_inter_bridge import followups
    from tests.test_followups import checked
    from tests.test_send_worker import settings

    base = datetime.now(UTC)
    user, draft_id, _, reply_id = response(connection, tmp_path, "positive")
    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft_id,
        version_no=draft.current.version_no,
        require_sender=True,
    )
    sends.queue(connection, user_id=user, draft_id=draft_id, now=base + timedelta(hours=1))
    run(
        connection,
        tmp_path,
        base + timedelta(hours=1) + LATER + timedelta(minutes=5),
        FakeGoogle(send=(200, {"id": "g3", "threadId": "T1"})),
    )
    at = base + timedelta(days=10)
    checked(connection, at)

    outcomes = followups.prepare_due(connection, settings(tmp_path), now=at)

    assert all(o.draft_id is None for o in outcomes)  # nothing prepared for the response


def test_b5_a_second_click_keeps_the_students_work_and_a_waiting_send_is_protected(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, _, reply_id = response(connection, tmp_path, "positive")
    first = replies.response_draft(connection, user_id=user, reply_id=reply_id)
    drafts.edit(
        connection,
        user_id=user,
        draft_id=draft_id,
        subject=first.current.subject,
        body=first.current.body + "\nP.S.",
    )

    again = replies.response_draft(connection, user_id=user, reply_id=reply_id)
    assert again.current.body.endswith("P.S.")  # returned as it is

    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft_id,
        version_no=again.current.version_no,
        require_sender=True,
    )
    second_reply = stored(
        connection,
        user,
        int(connection.execute("SELECT MIN(id) FROM email_sends").fetchone()[0]),
        "meeting",
        n=3,
    )
    with pytest.raises(SendError) as excinfo:
        replies.response_draft(connection, user_id=user, reply_id=second_reply)
    assert excinfo.value.code == "reply_response_conflict"


def test_b6_a_manual_type_drops_the_old_reason(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, _, reply_id = response(connection, tmp_path, "positive")

    changed = replies.change_class(
        connection, user_id=user, reply_id=reply_id, new_class="rejection"
    )

    assert changed.evidence == () and changed.rules == ("manual",)


def test_n2_a_malformed_professor_id_falls_back_to_ours(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, send_id = sent(connection, tmp_path, datetime.now(UTC))
    reply_id = stored(connection, user, send_id, "positive", their_id="<abc:123@[10.0.0.1]>")
    account = connection.execute(
        "SELECT sender_account_id FROM email_sends WHERE id = ?", (send_id,)
    ).fetchone()[0]

    in_reply_to, references, thread = replies.thread_for(connection, reply_id, account)

    assert in_reply_to == RFC and references == (RFC,) and thread == "T1"
    assert replies.thread_for(connection, reply_id, account + 1)[2] is None  # other mailbox


def test_salutation_follows_the_verified_title_and_no_double_re(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, draft_id, send_id, reply_id = response(connection, tmp_path, "positive")
    connection.execute("UPDATE faculty_members SET title = 'Research Scientist'")
    connection.execute(
        "UPDATE draft_versions SET subject = 'Re: Earlier thread' WHERE draft_id = ? "
        "AND version_no = "
        "(SELECT version_no FROM email_sends WHERE id = ?)",
        (draft_id, send_id),
    )

    draft = replies.response_draft(connection, user_id=user, reply_id=reply_id)

    assert draft.current.body.startswith("Dear Jane Doe,")
    assert draft.current.subject == "Re: Earlier thread"


def test_p1_an_overlong_professor_id_falls_back_to_ours(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, send_id = sent(connection, tmp_path, datetime.now(UTC))
    long_id = "<" + "a" * 200 + "@mail.example.edu>"
    reply_id = stored(connection, user, send_id, "positive", their_id=long_id)

    in_reply_to, references, _ = replies.thread_for(connection, reply_id, None)

    assert in_reply_to == RFC and references == (RFC,)


def test_p2_a_second_response_says_when_it_sets_aside_unapproved_edits(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, send_id, first = response(connection, tmp_path, "positive")
    second = stored(connection, user, send_id, "meeting", n=2)
    assert not replies.replaces_unapproved_response(connection, user_id=user, reply_id=first)

    replies.response_draft(connection, user_id=user, reply_id=first)

    assert not replies.replaces_unapproved_response(connection, user_id=user, reply_id=first)
    assert replies.replaces_unapproved_response(connection, user_id=user, reply_id=second)
