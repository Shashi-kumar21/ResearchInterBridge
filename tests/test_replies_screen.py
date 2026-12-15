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


def stored(connection: sqlite3.Connection, user: int, send_id: int, cls: str, n: int = 1) -> int:
    cursor = connection.execute(
        "INSERT INTO email_replies (user_id, send_id, gmail_message_id, gmail_thread_id, class, "
        "confidence, evidence_json, received_at, created_at, rfc_message_id) "
        "VALUES (?, ?, ?, 'T1', ?, 0.8, ?, ?, ?, ?)",
        (user, send_id, f"m{n}", cls, json.dumps(["happy to"]), f"2026-12-1{n}T10:00", "t", THEIRS),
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
        assert any("date and time" in flag for flag in version.flags)
    if cls == "documents":
        assert any("Only your CV" in flag for flag in version.flags)
    assert replies.get(connection, user_id=user, reply_id=reply_id).reviewed
    blocking = [
        f.code
        for f in drafts.lint_draft(connection, user_id=user, draft_id=draft_id, require_sender=True)
        if f.level == "block"
    ]
    assert blocking == []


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
            "VALUES (?, ?, 1, 'h', '<x@y>', 'sent', 't', 't', 't', 'T1', 't')",
            (user, draft_id),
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

    changed = client.put(f"/api/replies/{reply_id}", json={"reply_class": "neutral"})
    assert changed.status_code == 200 and changed.json()["reply_class"] == "neutral"
    assert client.post(f"/api/replies/{reply_id}/response").status_code == 409
    client.put(f"/api/replies/{reply_id}", json={"reply_class": "positive"})
    assert client.get("/api/replies").json()["new_count"] == 0  # reviewed by the change
    assert client.put("/api/replies/999", json={"reply_class": "neutral"}).status_code == 404
