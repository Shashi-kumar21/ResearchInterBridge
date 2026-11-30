"""Batch review and approval (task.md §3.9, ADR-030)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import batch, db, drafts, email_accounts, ratelimit, shortlist
from research_inter_bridge.api import create_app
from research_inter_bridge.errors import SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_drafts import student
from tests.test_gmail_oauth import settings
from tests.test_send_worker import VAULT
from tests.test_sends import professors

NOW = datetime(2027, 1, 6, 10, 0, tzinfo=UTC)  # a Wednesday morning in Berlin


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def setup(
    connection: sqlite3.Connection, tmp_path: Path, count: int
) -> tuple[int, list[int], list[int]]:
    """A student with Gmail and ``count`` professors; returns (user, faculty ids, draft ids)."""

    faculty_ids = professors(connection, count)
    user = student(connection, tmp_path)
    email_accounts.save_account(
        connection,
        VAULT,
        user_id=user,
        google_sub="sub-1",
        email="asha.rao@gmail.com",
        display_name="Asha Rao",
        refresh_token="1//r",
        scopes=("https://www.googleapis.com/auth/gmail.send",),
    )
    shortlist.add(connection, user, [shortlist.Target("faculty", f) for f in faculty_ids])
    results = batch.generate(connection, user_id=user, faculty_ids=faculty_ids)
    return user, faculty_ids, [r.draft_id for r in results if r.draft_id is not None]


def versions(
    connection: sqlite3.Connection, user: int, draft_ids: list[int]
) -> list[tuple[int, int]]:
    current = drafts.current_drafts(connection, user_id=user, draft_ids=draft_ids)
    return [(d, current[d].current.version_no) for d in draft_ids]


def test_generate_is_per_item_bounded_and_deduplicated(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_ids = professors(connection, 3)
    user = student(connection, tmp_path)
    shortlist.add(connection, user, [shortlist.Target("faculty", f) for f in faculty_ids[:2]])

    results = batch.generate(
        connection, user_id=user, faculty_ids=[*faculty_ids, faculty_ids[0], 99999]
    )

    assert [(r.ok, r.code) for r in results] == [
        (True, None),
        (True, None),
        (False, "not_shortlisted"),
        (False, "not_shortlisted"),
    ]
    with pytest.raises(SendError) as excinfo:
        batch.generate(connection, user_id=user, faculty_ids=list(range(1, 27)))
    assert excinfo.value.code == "batch_too_large"


def test_review_is_batched_without_history_and_private(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, draft_ids = setup(connection, tmp_path, 3)
    other = student(connection, tmp_path, email="ravi@example.edu")
    statements: list[str] = []
    connection.set_trace_callback(statements.append)

    items = batch.review(connection, settings(tmp_path), user_id=user, draft_ids=draft_ids, now=NOW)

    connection.set_trace_callback(None)
    assert [i.draft_id for i in items] == draft_ids
    first = items[0]
    assert first.professor == "Prof 0" and first.university == "Example University"
    assert first.sender_email == "asha.rao@gmail.com"
    assert first.cv_label is not None and first.cv_label.endswith(
        datetime.now(UTC).date().isoformat()
    )
    assert first.zone == "Europe/Berlin" and first.recommended_at == NOW.isoformat()
    assert first.lint == () and first.approved is False
    # No per-draft history load (get_draft orders every version by version_no DESC).
    assert not [s for s in statements if "ORDER BY version_no DESC" in s]
    assert batch.review(connection, settings(tmp_path), user_id=other, draft_ids=draft_ids) == ()


def test_approve_is_per_item_exact_and_idempotent(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, draft_ids = setup(connection, tmp_path, 4)
    pairs = versions(connection, user, draft_ids)
    # Draft 2 changed after review; draft 3 now fails lint.
    current = drafts.get_draft(connection, user_id=user, draft_id=draft_ids[1]).current
    drafts.edit(
        connection, user_id=user, draft_id=draft_ids[1], subject="New subject", body=current.body
    )
    drafts.edit(
        connection,
        user_id=user,
        draft_id=draft_ids[2],
        subject="RE: HI",
        body="Click here https://bit.ly/x",
    )
    pairs[2] = versions(connection, user, [draft_ids[2]])[0]
    other = student(connection, tmp_path, email="ravi@example.edu")

    results = batch.approve(connection, settings(tmp_path), user_id=user, items=pairs)

    assert [(r.ok, r.code) for r in results] == [
        (True, None),
        (False, "draft_changed"),
        (False, "draft_lint_blocked"),
        (True, None),
    ]
    audits = connection.execute(
        "SELECT metadata_json FROM audit_events WHERE action = 'draft.approved'"
    ).fetchall()
    assert len(audits) == 2 and audits[0][0].count("batch_id") == 1
    assert audits[0][0].split('"batch_id": ')[1][:18] == audits[1][0].split('"batch_id": ')[1][:18]

    again = batch.approve(connection, settings(tmp_path), user_id=user, items=[pairs[0], pairs[3]])
    assert all(r.ok for r in again)
    assert (
        connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE action = 'draft.approved'"
        ).fetchone()[0]
        == 2
    )

    foreign = batch.approve(connection, settings(tmp_path), user_id=other, items=[pairs[0]])
    assert (foreign[0].ok, foreign[0].code) == (False, "draft_missing")
    with pytest.raises(SendError) as excinfo:
        batch.approve(connection, settings(tmp_path), user_id=user, items=[pairs[0], pairs[0]])
    assert excinfo.value.code == "batch_duplicate_item"


def test_the_dry_run_predicts_plan_and_university_limits_and_writes_nothing(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, draft_ids = setup(connection, tmp_path, 7)
    batch.approve(
        connection, settings(tmp_path), user_id=user, items=versions(connection, user, draft_ids)
    )

    result = batch.preview(
        connection, settings(tmp_path), user_id=user, draft_ids=draft_ids, when="now", now=NOW
    )
    assert result.summary == {"scheduled": 5, "university_cap": 2}

    tight = settings(tmp_path, plan_free_daily=3)
    limited = batch.preview(
        connection, tight, user_id=user, draft_ids=draft_ids, when="now", now=NOW
    )
    assert limited.summary == {"scheduled": 3, "send_limit_day": 4}
    assert connection.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 0


def test_send_queues_each_approved_draft_once(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, draft_ids = setup(connection, tmp_path, 3)
    batch.approve(
        connection,
        settings(tmp_path),
        user_id=user,
        items=versions(connection, user, draft_ids[:2]),
    )

    first = batch.send(
        connection,
        settings(tmp_path),
        user_id=user,
        draft_ids=draft_ids,
        when="recommended",
        now=NOW,
    )
    again = batch.send(
        connection,
        settings(tmp_path),
        user_id=user,
        draft_ids=draft_ids,
        when="recommended",
        now=NOW,
    )

    assert [(r.ok, r.code) for r in first] == [
        (True, None),
        (True, None),
        (False, "send_not_approved"),
    ]
    assert [r.send_id for r in again[:2]] == [
        r.send_id for r in first[:2]
    ]  # double click: same sends
    assert connection.execute("SELECT COUNT(*) FROM email_sends").fetchone()[0] == 2
    assert first[0].send_after is not None


def test_batch_routes_and_the_batch_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import test_api_drafts as api_drafts

    config = settings(tmp_path, send_worker=False)
    with db.session(config.database_path) as connection:
        db.apply_migrations(connection)
        faculty_ids = professors(connection, 2)
    with TestClient(create_app(config)) as client:
        api_drafts.student(client)
        shortlisted = client.post(
            "/api/shortlist", json={"items": [{"type": "faculty", "id": f} for f in faculty_ids]}
        )
        assert shortlisted.status_code == 200, shortlisted.text
        generated = client.post("/api/batch/generate", json={"faculty_ids": faculty_ids})
        assert generated.status_code == 200, generated.text
        ids = [item["draft_id"] for item in generated.json()["items"]]

        review = client.get("/api/batch/review", params={"ids": ",".join(map(str, ids))})
        assert review.status_code == 200 and len(review.json()["items"]) == 2
        assert client.get("/api/batch/review", params={"ids": "1;DROP"}).status_code == 422

        items = [
            {"draft_id": i["draft_id"], "version_no": i["version_no"]}
            for i in review.json()["items"]
        ]
        approved = client.post("/api/batch/approve", json={"items": items}).json()["items"]
        # No Gmail account yet, so the sender check blocks approval, per item.
        assert {i["code"] for i in approved} == {"draft_lint_blocked"}

        preview = client.post("/api/batch/send/preview", json={"draft_ids": ids, "when": "now"})
        assert preview.json()["summary"] == {"send_not_approved": 2}

        monkeypatch.setattr(
            ratelimit,
            "BATCH_RULE",
            ratelimit.RateLimitRule(name="draft.batch", limit=3, window_seconds=600),
        )
        assert client.post("/api/batch/send", json={"draft_ids": ids}).status_code == 200
        assert client.post("/api/batch/send", json={"draft_ids": ids}).status_code == 429
        assert (
            client.post("/api/batch/generate", json={"faculty_ids": list(range(1, 27))}).status_code
            == 422
        )
