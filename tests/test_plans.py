"""Phase 10f: free sending plans (ADR-029)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_inter_bridge import cli, db, plans
from research_inter_bridge.auth import export_account_data, register
from research_inter_bridge.config import Settings
from research_inter_bridge.errors import ConfigError, SendError


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


@pytest.fixture
def user(connection: sqlite3.Connection) -> int:
    return register(
        connection,
        email="asha@example.edu",
        password="correct horse battery staple",
        consents=("personal_data", "document_processing"),
    ).user_id


def settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(database_path=tmp_path / "app.db", data_directory=tmp_path / "d", **overrides)  # type: ignore[arg-type]


def test_everyone_starts_free_and_the_owner_can_grant_established(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    config = settings(tmp_path)
    assert plans.limits_for(connection, config, user_id=user).user_daily == 20

    plans.grant(connection, user_id=user, plan="established", actor="cli")
    limits = plans.limits_for(connection, config, user_id=user)

    assert (limits.plan, limits.user_daily, limits.global_daily) == ("established", 50, 500)
    audit = connection.execute(
        "SELECT actor, metadata_json FROM audit_events WHERE action = 'plan.granted'"
    ).fetchone()
    assert audit[0] == "cli" and "established" in audit[1]
    assert export_account_data(connection, user)["send_plan"]["plan"] == "established"


def test_plan_limits_are_configurable_within_the_hard_limit(tmp_path: Path) -> None:
    assert settings(tmp_path, plan_free_daily=10, plan_established_daily=30).plan_free_daily == 10
    for bad in (
        {"plan_free_daily": 0},
        {"plan_established_daily": 51},
        {"plan_free_daily": 40, "plan_established_daily": 30},
        {"send_global_daily": 0},
    ):
        with pytest.raises(ConfigError):
            settings(tmp_path, **bad)


def test_unknown_plans_and_users_are_refused(connection: sqlite3.Connection, user: int) -> None:
    with pytest.raises(SendError):
        plans.grant(connection, user_id=user, plan="premium", actor="cli")
    with pytest.raises(SendError):
        plans.grant(connection, user_id=999, plan="established", actor="cli")


def _sent(connection: sqlite3.Connection, user: int, count: int, when: datetime) -> None:
    for index in range(count):
        connection.execute(
            "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
            "VALUES (?, 'faculty', ?, 'x', 'x')",
            (user, 1000 + index),
        )
        draft_id = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
            "status, send_after, created_at, updated_at) VALUES (?, ?, 1, 'h', ?, 'sent', ?, ?, ?)",
            (user, draft_id, f"<m{index}@x>", *(when.isoformat(),) * 3),
        )


def test_auto_promotion_is_off_until_phase_11(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    _sent(connection, user, 25, now - timedelta(days=20))

    assert plans.limits_for(connection, settings(tmp_path), user_id=user, now=now).plan == "free"

    promoted = plans.limits_for(
        connection,
        settings(tmp_path, plan_auto_promotion=True),
        user_id=user,
        now=now,
        promote=True,
    )
    assert promoted.plan == "established"
    source = connection.execute(
        "SELECT source FROM user_plans WHERE user_id = ?", (user,)
    ).fetchone()
    assert source[0] == "auto"


def test_auto_promotion_needs_age_and_volume(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    config = settings(tmp_path, plan_auto_promotion=True)
    _sent(connection, user, 25, now - timedelta(days=5))

    assert plans.limits_for(connection, config, user_id=user, now=now, promote=True).plan == "free"


def test_plans_are_deleted_with_the_account(connection: sqlite3.Connection, user: int) -> None:
    plans.grant(connection, user_id=user, plan="established", actor="cli")
    connection.execute("DELETE FROM users WHERE id = ?", (user,))

    assert connection.execute("SELECT COUNT(*) FROM user_plans").fetchone()[0] == 0


def test_the_cli_grants_a_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "cli.db"
    monkeypatch.setenv("RIB_DATABASE_PATH", str(path))
    monkeypatch.setenv("RIB_DATA_DIRECTORY", str(tmp_path / "data"))
    with db.session(path) as connection:
        db.apply_migrations(connection)
        user = register(
            connection,
            email="asha@example.edu",
            password="correct horse battery staple",
            consents=("personal_data", "document_processing"),
        ).user_id

    assert cli.main(["plan-grant", "--user-id", str(user), "--plan", "established"]) == 0
    assert '"established"' in capsys.readouterr().out
    assert cli.main(["plan-grant", "--user-id", "999", "--plan", "established"]) == 1
