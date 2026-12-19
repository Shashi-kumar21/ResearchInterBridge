"""Phase 10f: free sending plans (ADR-029)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_inter_bridge import cli, db, plans, replies, reply_check, send_health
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


def _account(connection: sqlite3.Connection, user: int, *, tracking: bool = True) -> int:
    connection.execute(
        "INSERT INTO connected_email_accounts (user_id, provider, google_sub, email, "
        "refresh_token_enc, scopes, connected_at, updated_at, reply_tracking, tracking_since, "
        "reply_ok_at) VALUES (?, 'gmail', 'g', 'asha@gmail.com', 'x', 's', 't', 't', ?, ?, ?)",
        (
            user,
            int(tracking),
            "2020-01-01T00:00:00+00:00" if tracking else None,
            datetime.now(UTC).isoformat() if tracking else None,
        ),
    )
    return int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])


def _sent(
    connection: sqlite3.Connection,
    user: int,
    count: int,
    when: datetime,
    *,
    account: int | None = None,
    follow_up_of: int | None = None,
    reply_to: int | None = None,
) -> list[int]:
    """``count`` sent emails, one minute apart from ``when``; returns their send ids."""

    if account is None:
        found = connection.execute(
            "SELECT id FROM connected_email_accounts WHERE user_id = ?", (user,)
        ).fetchone()
        account = int(found[0]) if found else _account(connection, user)
    ids = []
    for index in range(count):
        at = (when + timedelta(minutes=index)).isoformat()
        connection.execute(
            "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
            "VALUES (?, 'faculty', "
            "(SELECT COALESCE(MAX(target_id), 999) + 1 FROM email_drafts), 'x', 'x')",
            (user,),
        )
        draft_id = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        connection.execute(
            "INSERT INTO draft_versions (draft_id, user_id, version_no, source, subject, body, "
            "evidence_json, flags_json, body_norm_sha256, content_sha256, created_at, "
            "follow_up_of_send_id, reply_to_reply_id) "
            "VALUES (?, ?, 1, 'generated', 's', 'b', '[]', '[]', 'h', 'h', 'x', ?, ?)",
            (draft_id, user, follow_up_of, reply_to),
        )
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
            "status, send_after, created_at, updated_at, claimed_at, sender_account_id, "
            "follow_up_of_send_id, kind) VALUES (?, ?, 1, 'h', ?, 'sent', ?, ?, ?, ?, ?, ?, ?)",
            (
                user,
                draft_id,
                f"<m{draft_id}@x>",
                at,
                at,
                at,
                at,
                account,
                follow_up_of,
                "follow_up" if follow_up_of else "response" if reply_to else "first",
            ),
        )
        ids.append(int(connection.execute("SELECT last_insert_rowid()").fetchone()[0]))
    return ids


def _reply(
    connection: sqlite3.Connection,
    user: int,
    send_id: int,
    cls: str,
    *,
    when: datetime,
    status: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO email_replies (user_id, send_id, gmail_message_id, class, original_class, "
        "confidence, bounce_status, received_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, 1.0, ?, ?, 'x')",
        (user, send_id, f"r{send_id}{cls}", cls, cls, status, when.isoformat()),
    )


def _promote(connection: sqlite3.Connection, user: int, tmp_path: Path, **flags: object) -> str:
    config = settings(tmp_path, plan_auto_promotion=True, **flags)
    return plans.limits_for(connection, config, user_id=user, promote=True).plan


NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=20)


def test_auto_promotion_is_off_by_default(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    _sent(connection, user, 25, OLD)

    assert settings(tmp_path).plan_auto_promotion is False
    limits = plans.limits_for(connection, settings(tmp_path), user_id=user, promote=True)
    assert limits.plan == "free"


def test_a_healthy_tracked_history_is_promoted_and_audited_with_counts_only(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    _sent(connection, user, 25, OLD)

    assert _promote(connection, user, tmp_path) == "established"
    row = connection.execute("SELECT source FROM user_plans WHERE user_id = ?", (user,)).fetchone()
    assert row[0] == "auto"
    audit = connection.execute(
        "SELECT actor, metadata_json FROM audit_events WHERE action = 'plan.promoted'"
    ).fetchone()
    assert audit[0] == "system" and "@" not in audit[1] and '"window": 25' in audit[1]


def test_auto_promotion_needs_age_and_volume(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    _sent(connection, user, 25, NOW - timedelta(days=5))
    assert send_health.measure(connection, user_id=user, now=NOW).reasons[0] == "too_new"
    assert _promote(connection, user, tmp_path) == "free"


def test_nineteen_is_too_few(connection: sqlite3.Connection, user: int, tmp_path: Path) -> None:
    _sent(connection, user, 19, OLD)
    assert "too_few_sent" in send_health.measure(connection, user_id=user, now=NOW).reasons
    assert _promote(connection, user, tmp_path) == "free"


def test_follow_ups_and_responses_do_not_count_as_sends(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    first = _sent(connection, user, 15, OLD)
    _sent(connection, user, 5, OLD + timedelta(hours=1), follow_up_of=first[0])
    _reply(connection, user, first[1], "positive", when=OLD)
    reply_id = int(connection.execute("SELECT MAX(id) FROM email_replies").fetchone()[0])
    _sent(connection, user, 5, OLD + timedelta(hours=2), reply_to=reply_id)

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert (health.sent, health.window) == (15, 15)
    assert _promote(connection, user, tmp_path) == "free"


def test_the_bounce_rate_uses_only_the_last_fifty(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    old = _sent(connection, user, 10, OLD - timedelta(days=30))
    for send_id in old:  # all ten bounced, but long ago
        _reply(connection, user, send_id, "bounce", when=OLD, status="5.1.1")
    recent = _sent(connection, user, 50, OLD)
    for send_id in recent[:2]:  # 2/50 = 4%
        _reply(connection, user, send_id, "bounce", when=OLD, status="5.1.1")

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert (health.window, health.hard_bounces, health.hard_bounce_rate) == (50, 2, 0.04)
    assert _promote(connection, user, tmp_path) == "established"


def test_more_than_five_percent_hard_bounces_blocks_and_soft_ones_do_not_count(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 40, OLD)
    for send_id in ids[:3]:  # 3/40 = 7.5%: one has no readable code, still hard
        _reply(
            connection,
            user,
            send_id,
            "bounce",
            when=OLD,
            status="5.1.1" if send_id != ids[2] else None,
        )
    for send_id in ids[3:10]:
        _reply(connection, user, send_id, "bounce", when=OLD, status="4.2.2")

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert health.hard_bounces == 3 and "bounce_rate" in health.reasons
    assert _promote(connection, user, tmp_path) == "free"


def test_a_stop_in_the_last_thirty_days_blocks(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 25, NOW - timedelta(days=60))
    _reply(connection, user, ids[0], "stop", when=NOW - timedelta(days=29))
    assert _promote(connection, user, tmp_path) == "free"

    connection.execute(
        "UPDATE email_replies SET received_at = ?", ((NOW - timedelta(days=31)).isoformat(),)
    )
    assert _promote(connection, user, tmp_path) == "established"


def test_missing_signals_are_never_healthy(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    """Without reply tracking, bounces and stops are invisible: no promotion (QA)."""

    account = _account(connection, user, tracking=False)
    _sent(connection, user, 25, OLD, account=account)

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert health.uncovered == 25 and "signals_missing" in health.reasons
    assert health.complaints is None
    assert _promote(connection, user, tmp_path) == "free"


def test_a_stale_check_waits(connection: sqlite3.Connection, user: int, tmp_path: Path) -> None:
    _sent(connection, user, 25, OLD)
    connection.execute("UPDATE connected_email_accounts SET needs_reauth = 1")
    assert _promote(connection, user, tmp_path) == "free"


def test_recent_sends_settle_before_they_count(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    _sent(connection, user, 10, OLD)
    _sent(connection, user, 15, NOW - timedelta(hours=1))  # a bounce may still be on its way

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert (health.sent, health.window) == (25, 10)
    assert _promote(connection, user, tmp_path) == "free"


def test_h1_correcting_a_stop_does_not_clear_the_record(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 25, OLD)
    _reply(connection, user, ids[0], "stop", when=NOW - timedelta(days=3))
    reply_id = int(connection.execute("SELECT MAX(id) FROM email_replies").fetchone()[0])

    replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="neutral")

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert "recent_stop_corrected" in health.reasons and "recent_stop" not in health.reasons
    assert _promote(connection, user, tmp_path) == "free"


def test_h1_an_unsure_reply_in_the_window_is_not_healthy(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 25, OLD)
    _reply(connection, user, ids[0], "needs_review", when=NOW - timedelta(days=3))
    reply_id = int(connection.execute("SELECT MAX(id) FROM email_replies").fetchone()[0])
    assert _promote(connection, user, tmp_path) == "free"

    replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="positive")
    assert _promote(connection, user, tmp_path) == "free"  # still unclear for 30 days


def test_h2_editing_drafts_never_hides_a_bounce(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 25, OLD)
    for send_id in ids[:4]:
        _reply(connection, user, send_id, "bounce", when=OLD, status="5.1.1")
    # Every version behind those sends is pruned (as 20 edits would do).
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute("DELETE FROM draft_versions")
    connection.execute("PRAGMA foreign_keys = ON")

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert (health.sent, health.hard_bounces) == (25, 4) and "bounce_rate" in health.reasons
    assert _promote(connection, user, tmp_path) == "free"


def test_h3_the_reply_sweep_cannot_reset_the_bounce_rate(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 30, NOW - timedelta(days=400))
    for send_id in ids[:10]:
        _reply(connection, user, send_id, "bounce", when=NOW - timedelta(days=400), status="5.1.1")

    reply_check.sweep(connection, now=NOW)

    health = send_health.measure(connection, user_id=user, now=NOW)
    assert health.window == 0 and "too_few_sent" in health.reasons  # outside retention
    assert _promote(connection, user, tmp_path) == "free"


def test_q1_promotion_stops_early_for_new_students(
    connection: sqlite3.Connection, user: int
) -> None:
    _sent(connection, user, 5, NOW - timedelta(days=3))
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    health = send_health.measure(connection, user_id=user, now=NOW, stop_early=True)
    connection.set_trace_callback(None)

    assert set(health.reasons) == {"too_new", "too_few_sent"} and len(statements) == 1


def _promoted(connection: sqlite3.Connection, user: int, tmp_path: Path) -> list[int]:
    ids = _sent(connection, user, 25, OLD)
    assert _promote(connection, user, tmp_path) == "established"
    return ids


def test_d1_bounces_take_an_automatic_promotion_back_and_it_is_audited(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _promoted(connection, user, tmp_path)
    for send_id in ids[:5]:  # 5/25 = 20%
        _reply(connection, user, send_id, "bounce", when=OLD, status="5.1.1")

    assert _promote(connection, user, tmp_path) == "free"
    audit = connection.execute(
        "SELECT actor, metadata_json FROM audit_events WHERE action = 'plan.demoted'"
    ).fetchone()
    assert audit[0] == "system" and "bounce_rate" in audit[1] and "@" not in audit[1]


def test_d1_a_recent_stop_takes_it_back(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _promoted(connection, user, tmp_path)
    _reply(connection, user, ids[0], "stop", when=NOW - timedelta(days=1))

    assert _promote(connection, user, tmp_path) == "free"


def test_d1_relabelling_a_stop_does_not_avoid_demotion(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    """QA D1 on #81: the student corrects the stop before the next queue."""

    ids = _promoted(connection, user, tmp_path)
    _reply(connection, user, ids[0], "stop", when=NOW - timedelta(days=1))
    reply_id = int(connection.execute("SELECT MAX(id) FROM email_replies").fetchone()[0])
    replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="neutral")

    assert _promote(connection, user, tmp_path) == "free"
    audit = connection.execute(
        "SELECT metadata_json FROM audit_events WHERE action = 'plan.demoted'"
    ).fetchone()
    assert "recent_stop_corrected" in audit[0]


def test_d1_an_unsure_reply_without_a_stop_does_not_demote(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _promoted(connection, user, tmp_path)
    _reply(connection, user, ids[0], "needs_review", when=NOW - timedelta(days=1))

    assert "reply_unclear" in send_health.measure(connection, user_id=user, now=NOW).reasons
    assert _promote(connection, user, tmp_path) == "established"


def test_d1_no_automatic_re_promotion_after_a_demotion(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _promoted(connection, user, tmp_path)
    _reply(connection, user, ids[0], "stop", when=NOW - timedelta(days=1))
    assert _promote(connection, user, tmp_path) == "free"

    connection.execute("DELETE FROM email_replies")  # healthy again
    assert _promote(connection, user, tmp_path) == "free"  # only the Owner can grant it back
    plans.grant(connection, user_id=user, plan="established", actor="cli")
    assert _promote(connection, user, tmp_path) == "established"


def test_d1_owner_grants_and_missing_signals_are_never_demoted(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _sent(connection, user, 25, OLD)
    plans.grant(connection, user_id=user, plan="established", actor="cli")
    for send_id in ids[:10]:
        _reply(connection, user, send_id, "bounce", when=OLD, status="5.1.1")
    assert _promote(connection, user, tmp_path) == "established"  # Owner grant untouched


def test_d1_a_stale_check_alone_does_not_demote(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    _promoted(connection, user, tmp_path)
    connection.execute("UPDATE connected_email_accounts SET needs_reauth = 1")
    assert _promote(connection, user, tmp_path) == "established"


def test_d1_nothing_changes_while_the_flag_is_off(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    ids = _promoted(connection, user, tmp_path)
    _reply(connection, user, ids[0], "stop", when=NOW - timedelta(days=1))
    limits = plans.limits_for(connection, settings(tmp_path), user_id=user, promote=True)
    assert limits.plan == "established"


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
