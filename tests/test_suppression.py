"""Phase 10i: the suppression list (task.md §14.3)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import cli, db, drafts, suppression
from research_inter_bridge.auth import export_account_data, register
from research_inter_bridge.errors import SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_drafts import professor, student
from tests.test_gmail_send import FakeGoogle
from tests.test_send_worker import LATER, api, queued, run, status_of  # noqa: F401

PROF = "jane.doe@cs.example.edu"


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def test_addresses_are_normalised_and_matched_exactly(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = student(connection, tmp_path)

    entry = suppression.add(connection, user_id=user, address="  Jane.Doe@CS.Example.edu ")

    assert entry.address == PROF
    assert (
        suppression.reason_for(connection, user_id=user, address="JANE.DOE@cs.example.edu")
        == "opt_out"
    )
    assert (
        suppression.reason_for(connection, user_id=user, address="jane.doe@cs.example.edu.au")
        is None
    )
    assert suppression.reason_for(connection, user_id=user, address=None) is None
    with pytest.raises(SendError):
        suppression.add(connection, user_id=user, address="not-an-address")
    with pytest.raises(SendError):
        suppression.add(connection, user_id=user, address=PROF, reason="hard_bounce")


def test_per_student_entries_are_private_exported_and_deleted_with_the_account(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = student(connection, tmp_path)
    other = student(connection, tmp_path, email="ravi@example.edu")
    suppression.add(connection, user_id=user, address=PROF)
    suppression.add(connection, user_id=user, address=PROF)  # idempotent

    assert suppression.reason_for(connection, user_id=other, address=PROF) is None
    exported = export_account_data(connection, user)["suppressed_addresses"]
    assert [(e["address"], e["reason"]) for e in exported] == [(PROF, "opt_out")]
    connection.execute("DELETE FROM users WHERE id = ?", (user,))
    assert connection.execute("SELECT COUNT(*) FROM suppressed_addresses").fetchone()[0] == 0


def test_a_global_entry_blocks_everyone_and_holds_no_student_id(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    first = student(connection, tmp_path)
    second = student(connection, tmp_path, email="ravi@example.edu")

    suppression.add_global(connection, address=PROF, reason="hard_bounce")

    assert suppression.reason_for(connection, user_id=first, address=PROF) == "hard_bounce"
    assert suppression.reason_for(connection, user_id=second, address=PROF) == "hard_bounce"
    columns = [r[1] for r in connection.execute("PRAGMA table_info(global_suppressions)")]
    assert columns == ["address", "reason", "created_at"]
    assert export_account_data(connection, first)["suppressed_addresses"] == []
    with pytest.raises(SendError):
        suppression.add_global(connection, address=PROF, reason="opt_out")


def test_the_lookup_is_one_indexed_query(connection: sqlite3.Connection) -> None:
    plan = " ".join(
        str(tuple(row))
        for row in connection.execute(
            "EXPLAIN QUERY PLAN SELECT reason FROM suppressed_addresses WHERE user_id = ? "
            "AND address = ? UNION ALL SELECT reason FROM global_suppressions WHERE address = ? "
            "LIMIT 1",
            (1, "a@b.c", "a@b.c"),
        )
    )

    assert "SCAN" not in plan.replace("SCAN CONSTANT", "")
    assert plan.count("USING") >= 2  # both primary keys


def test_the_audit_records_a_hash_never_the_address(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = student(connection, tmp_path)
    suppression.add(connection, user_id=user, address=PROF)
    suppression.add_global(connection, address="x@example.org", reason="stop")

    audit = "\n".join(
        r[0] + r[1]
        for r in connection.execute(
            "SELECT target_id, metadata_json FROM audit_events WHERE action = 'suppression.added'"
        )
    )
    assert PROF not in audit and "x@example.org" not in audit
    assert suppression.digest(PROF) in audit


def test_a_suppressed_recipient_blocks_lint_queue_and_claim(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    user, draft_id, send = queued(connection, tmp_path, now)

    suppression.add(connection, user_id=user, address=PROF)

    # Claim-time re-check cancels the already queued send.
    run(connection, tmp_path, now + LATER, FakeGoogle())
    assert status_of(connection, send.id)[:2] == ("cancelled", "recipient_suppressed")
    # Lint blocks approval with a clear message.
    findings = {f.code: f for f in drafts.lint_draft(connection, user_id=user, draft_id=draft_id)}
    assert findings["recipient_suppressed"].level == "block"
    assert "do-not-contact" in findings["recipient_suppressed"].message
    # Queue refuses.
    from research_inter_bridge import sends

    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=user, draft_id=draft_id, now=now)
    assert excinfo.value.code == "recipient_suppressed"


def test_queue_refuses_a_globally_suppressed_address(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    from research_inter_bridge import sends

    now = datetime.now(UTC)
    user, draft_id, send = queued(connection, tmp_path, now)
    sends.cancel(connection, user_id=user, send_id=send.id, now=now)
    suppression.add_global(connection, address=PROF, reason="stop")

    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=user, draft_id=draft_id, now=now)

    assert excinfo.value.code == "recipient_suppressed"


def test_suppression_routes(api: tuple[TestClient, int]) -> None:  # noqa: F811
    client, draft_id = api

    added = client.post("/api/suppressions", json={"address": "Jane.Doe@cs.example.edu"})
    assert added.status_code == 201 and added.json()["address"] == PROF
    assert client.get("/api/suppressions").json()["entries"][0]["reason"] == "opt_out"
    assert client.post("/api/suppressions", json={"address": "nope"}).status_code == 400

    refused = client.post(f"/api/drafts/{draft_id}/send", json={})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "recipient_suppressed"
    lint = client.get(f"/api/drafts/{draft_id}").json()["lint"]
    assert "recipient_suppressed" in {f["code"] for f in lint}
    client.cookies.clear()
    assert client.get("/api/suppressions").status_code == 401


def test_the_operator_cli_adds_a_global_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "cli.db"
    monkeypatch.setenv("RIB_DATABASE_PATH", str(path))
    monkeypatch.setenv("RIB_DATA_DIRECTORY", str(tmp_path / "data"))

    assert (
        cli.main(["suppress-global", "--address", "Bounce@Example.org", "--reason", "hard_bounce"])
        == 0
    )
    assert '"bounce@example.org"' in capsys.readouterr().out
    with db.session(path) as connection:
        user = register(
            connection,
            email="asha@example.edu",
            password="correct horse battery staple",
            consents=("personal_data", "document_processing"),
        ).user_id
        assert (
            suppression.reason_for(connection, user_id=user, address="bounce@example.org")
            == "hard_bounce"
        )
    assert cli.main(["suppress-global", "--address", "bad", "--reason", "stop"]) == 1


def test_a_new_draft_to_a_suppressed_address_is_blocked_before_approval(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    suppression.add(connection, user_id=user, address=PROF)

    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)

    with pytest.raises(Exception) as excinfo:
        drafts.approve(
            connection, user_id=user, draft_id=draft.id, version_no=draft.current.version_no
        )
    assert getattr(excinfo.value, "code", None) == "draft_lint_blocked"
