"""Phase 12b: the dashboard home (task.md §3.14)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import dashboard, db
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_followups import prepare, sent
from tests.test_send_worker import settings


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def _program(connection: sqlite3.Connection, user: int, name: str, closing: str) -> int:
    connection.execute(
        "INSERT INTO programs (canonical_key, name, official_url, closing_date, status, "
        "last_checked_at, created_at, updated_at) VALUES (?, ?, ?, ?, 'open', ?, 't', 't')",
        (name.lower(), name, f"https://uni.example/{name}", closing, "2026-12-01T00:00:00+00:00"),
    )
    program = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
    connection.execute(
        "INSERT INTO shortlist_items (user_id, target_type, target_id, status, created_at, "
        "updated_at) VALUES (?, 'program', ?, 'shortlisted', 't', 't')",
        (user, program),
    )
    return program


def test_the_home_counts_every_workflow(connection: sqlite3.Connection, tmp_path: Path) -> None:
    base = datetime.now(UTC)
    user, _, send_id = sent(connection, tmp_path, base)
    prepare(connection, tmp_path, base + timedelta(days=10))
    connection.execute(
        "INSERT INTO email_replies (user_id, send_id, gmail_message_id, class, original_class, "
        "confidence, bounce_status, received_at, created_at) "
        "VALUES (?, ?, 'b1', 'bounce', 'bounce', 1.0, '5.1.1', ?, 't')",
        (user, send_id, base.isoformat()),
    )
    today = (base + timedelta(days=10)).date()
    _program(connection, user, "Past", (today - timedelta(days=1)).isoformat())
    for n in range(7):
        _program(connection, user, f"P{n}", (today + timedelta(days=n + 1)).isoformat())

    home = dashboard.build(
        connection, settings(tmp_path), user_id=user, now=base + timedelta(days=10)
    )

    assert home.sends["sent"] == 1 and home.sends["bounced"] == 1
    assert home.replies == {"bounce": 1}
    assert home.follow_ups_pending == 1
    assert home.drafts["total"] == 1
    assert home.accounts["connected"] >= 1
    assert home.shortlist == {"program": 8}
    # The next five upcoming deadlines, past ones left out, each with its source.
    assert [d.name for d in home.deadlines] == ["P0", "P1", "P2", "P3", "P4"]
    assert home.deadlines[0].official_url and home.deadlines[0].last_checked_at
    assert home.plan == "free" and home.daily_cap == 20
    assert "too_few_sent" in home.health_reasons
    assert home.notifications_unread == 1  # the prepared follow-up


def test_the_number_of_queries_does_not_grow_with_the_data(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """QA n2 on #82: a fixed number of statements, measured."""

    user, _, send_id = sent(connection, tmp_path)
    config = settings(tmp_path)

    def statements() -> int:
        seen: list[str] = []
        connection.set_trace_callback(seen.append)
        dashboard.build(connection, config, user_id=user)
        connection.set_trace_callback(None)
        return len(seen)

    few = statements()
    for n in range(40):
        connection.execute(
            "INSERT INTO email_replies (user_id, send_id, gmail_message_id, class, confidence, "
            "received_at, created_at) VALUES (?, ?, ?, 'neutral', 0.9, 't', 't')",
            (user, send_id, f"n{n}"),
        )
        _program(connection, user, f"Q{n}", "2099-01-01")

    assert statements() == few
    assert few <= 30


def test_the_route_is_scoped_to_the_student(tmp_path: Path) -> None:
    from research_inter_bridge.api import create_app
    from research_inter_bridge.config import Settings
    from tests.test_api_drafts import student

    config = Settings(database_path=tmp_path / "api.db", data_directory=tmp_path / "d")  # type: ignore[call-arg]
    with TestClient(create_app(config)) as client:
        student(client)
        body = client.get("/api/dashboard").json()
        assert body["sends"] == {"bounced": 0} and body["deadlines"] == []
        assert body["plan"] == "free" and body["notifications_unread"] == 0
        assert 0 <= body["profile_percent"] <= 100
        assert client.get("/api/dashboard").headers["cache-control"] == "no-store"
        client.cookies.clear()
        assert client.get("/api/dashboard").status_code == 401


def test_a_new_student_without_a_profile_gets_a_home_screen(tmp_path: Path) -> None:
    """QA B1 on #84: sign-in continues here before any profile exists."""

    from research_inter_bridge.api import create_app
    from research_inter_bridge.config import Settings
    from tests.test_api_drafts import CONSENTS, PASSWORD

    config = Settings(database_path=tmp_path / "api.db", data_directory=tmp_path / "d")  # type: ignore[call-arg]
    with TestClient(create_app(config)) as client:
        registered = client.post(
            "/api/auth/register",
            json={"email": "new@example.edu", "password": PASSWORD, "consents": CONSENTS},
        )
        assert registered.status_code == 201

        response = client.get("/api/dashboard")

        assert response.status_code == 200
        body = response.json()
        assert body["has_profile"] is False and body["profile_percent"] == 0
        assert len(body["profile_missing"]) >= 5
        assert body["drafts"] == {"total": 0, "approved": 0} and body["sends"] == {"bounced": 0}
        assert body["follow_ups_pending"] == 0 and body["plan"] == "free"
