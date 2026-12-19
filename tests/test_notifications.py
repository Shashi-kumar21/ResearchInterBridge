"""Phase 12a: in-app notifications (ADR-033)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, email_accounts, notifications, plans, reply_check
from research_inter_bridge.auth import export_account_data
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_reply_check import NOW, FakeGmail, added, check, tracked
from tests.test_reply_check import reply as reply_message


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def kinds(connection: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return [
        (str(r[0]), str(r[1]), str(r[2]))
        for r in connection.execute(
            "SELECT kind, target_type, event_key FROM notifications ORDER BY id"
        )
    ]


def test_a_positive_reply_notifies_once_with_no_content(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, message_id = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [added(("m1", "T1", ["INBOX"]))]
    gmail.messages["m1"] = reply_message("m1", "T1", message_id, "Happy to talk, let us meet.")

    check(connection, tmp_path, user, account, gmail)
    check(connection, tmp_path, user, account, gmail, now=NOW + timedelta(minutes=20))

    found = kinds(connection)
    assert len(found) == 1 and found[0][1] == "email_reply"
    assert found[0][0] in ("reply_answerable", "reply_needs_review")
    columns = [r[1] for r in connection.execute("PRAGMA table_info(notifications)")]
    assert not {"body", "subject", "text", "email", "name"} & set(columns)


def test_each_reply_kind_and_bounce_rule(connection: sqlite3.Connection, tmp_path: Path) -> None:
    user, _, _ = tracked(connection, tmp_path)
    send_id = int(connection.execute("SELECT id FROM email_sends").fetchone()[0])
    with db.transaction(connection):
        for reply_id, cls, status in (
            (1, "positive", None),
            (2, "needs_review", None),
            (3, "neutral", None),
            (4, "bounce", "4.2.2"),  # temporary: not news
            (5, "bounce", "5.1.1"),
        ):
            notifications.for_reply(
                connection,
                user_id=user,
                reply_id=reply_id,
                send_id=send_id,
                cls=cls,
                bounce_status=status,
            )

    assert kinds(connection) == [
        ("reply_answerable", "email_reply", "reply:1"),
        ("reply_needs_review", "email_reply", "reply:2"),
        ("send_bounced", "email_send", f"send:{send_id}"),
    ]


def test_repeat_events_notify_again_and_retries_do_not(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """QA B1 on #82: keyed on the event, not the target."""

    user, account, _ = tracked(connection, tmp_path)

    email_accounts.mark_needs_reauth(connection, account_id=account)
    email_accounts.mark_needs_reauth(connection, account_id=account)  # still flagged: no repeat
    connection.execute("UPDATE connected_email_accounts SET needs_reauth = 0")  # reconnected
    email_accounts.mark_needs_reauth(connection, account_id=account)

    plans.grant(connection, user_id=user, plan="established", actor="cli")
    plans.grant(connection, user_id=user, plan="free", actor="cli")

    found = [k for k, _, _ in kinds(connection)]
    assert found.count("account_needs_reauth") == 2
    assert found.count("plan_changed") == 2

    with db.transaction(connection):
        for _ in range(2):  # the same event twice
            notifications.add(
                connection,
                user_id=user,
                kind="follow_up_ready",
                target_type="email_draft",
                target_id=1,
                event_key="send:7",
            )
        notifications.add(
            connection,
            user_id=user,
            kind="follow_up_ready",
            target_type="email_draft",
            target_id=1,
            event_key="send:8",  # a second email on the same draft
        )
    assert [k for k, _, _ in kinds(connection)].count("follow_up_ready") == 2


def test_failed_and_unknown_sends_notify(connection: sqlite3.Connection, tmp_path: Path) -> None:
    from research_inter_bridge import send_worker

    user, _, _ = tracked(connection, tmp_path)
    send_id = int(connection.execute("SELECT id FROM email_sends").fetchone()[0])
    connection.execute(
        "UPDATE email_sends SET status = 'sending', updated_at = ? WHERE id = ?",
        ((NOW - timedelta(hours=2)).isoformat(), send_id),
    )

    send_worker.recover_stale(connection, now=NOW)

    assert kinds(connection) == [("send_unknown", "email_send", f"send:{send_id}")]
    assert user


def test_lost_tracking_notifies(connection: sqlite3.Connection, tmp_path: Path) -> None:
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})]

    result = check(connection, tmp_path, user, account, gmail)

    assert result.status == "tracking_lost"
    assert [k for k, _, _ in kinds(connection)] == ["reply_tracking_lost"]


def test_listing_marks_missing_targets_and_reads(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, _ = tracked(connection, tmp_path)
    with db.transaction(connection):
        notifications.add(
            connection,
            user_id=user,
            kind="reply_answerable",
            target_type="email_reply",
            target_id=999,
            event_key="reply:999",
        )
        notifications.add(
            connection,
            user_id=user,
            kind="plan_changed",
            target_type="user",
            target_id=user,
            event_key="audit:1",
        )

    items = notifications.listing(connection, user_id=user)
    by_kind = {n.kind: n for n in items}
    assert by_kind["reply_answerable"].available is False  # swept or deleted
    assert by_kind["plan_changed"].available is True
    assert notifications.unread_count(connection, user_id=user) == 2

    notifications.mark_read(connection, user_id=user, notification_id=by_kind["plan_changed"].id)
    assert notifications.unread_count(connection, user_id=user) == 1
    assert notifications.mark_all_read(connection, user_id=user) == 1
    exported = export_account_data(connection, user)["notifications"]
    assert len(exported) == 2 and "event_key" not in exported[0]


def test_sweep_and_account_deletion(connection: sqlite3.Connection, tmp_path: Path) -> None:
    user, _, _ = tracked(connection, tmp_path)
    old = datetime(2025, 1, 1, tzinfo=UTC)
    with db.transaction(connection):
        for n in range(3):
            notifications.add(
                connection,
                user_id=user,
                kind="plan_changed",
                target_type="user",
                target_id=user,
                event_key=f"audit:{n}",
                now=old if n < 2 else NOW,
            )
    connection.execute(
        "UPDATE notifications SET read_at = ? WHERE event_key = 'audit:0'", (old.isoformat(),)
    )

    # Read and 90 days old: gone. Unread and 2 years old: gone. Recent: kept.
    assert notifications.sweep(connection, now=NOW) == 2
    assert reply_check is not None
    connection.execute("DELETE FROM users WHERE id = ?", (user,))
    assert connection.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0


def test_routes_are_scoped_and_content_free(tmp_path: Path) -> None:
    from research_inter_bridge.api import create_app
    from research_inter_bridge.config import Settings
    from tests.test_api_drafts import client as _client  # noqa: F401
    from tests.test_api_drafts import student

    config = Settings(database_path=tmp_path / "api.db", data_directory=tmp_path / "d")  # type: ignore[call-arg]
    with TestClient(create_app(config)) as client:
        student(client)
        with db.session(config.database_path) as connection:
            user = int(connection.execute("SELECT id FROM users").fetchone()[0])
            plans.grant(connection, user_id=user, plan="established", actor="cli")

        assert client.get("/api/notifications/count").json() == {"unread": 1}
        listing = client.get("/api/notifications").json()
        item = listing["notifications"][0]
        assert item["kind"] == "plan_changed" and item["available"] is True
        assert set(item) == {
            "id",
            "kind",
            "target_type",
            "target_id",
            "created_at",
            "read_at",
            "available",
            "draft_id",
        }
        assert client.post(f"/api/notifications/{item['id']}/read").status_code == 204
        assert client.get("/api/notifications/count").json() == {"unread": 0}
        assert client.post("/api/notifications/999/read").status_code == 404
        assert client.post("/api/notifications/read-all").json() == {"unread": 0}


def test_a_prepared_follow_up_notifies(connection: sqlite3.Connection, tmp_path: Path) -> None:
    from tests.test_followups import prepare, sent

    base = datetime.now(UTC)
    _, draft_id, send_id = sent(connection, tmp_path, base)
    prepare(connection, tmp_path, base + timedelta(days=10))

    assert kinds(connection) == [("follow_up_ready", "email_draft", f"send:{send_id}")]
    target = connection.execute("SELECT target_id FROM notifications").fetchone()[0]
    assert target == draft_id
