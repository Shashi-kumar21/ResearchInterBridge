"""Phase 12c: the student's own activity, and cancel notices (ADR-033)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import activity, db, notifications, send_worker
from research_inter_bridge.auth import register
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def _user(connection: sqlite3.Connection, email: str) -> int:
    return register(
        connection,
        email=email,
        password="correct horse battery staple",
        consents=("personal_data", "document_processing"),
    ).user_id


def test_only_own_allowlisted_events_without_metadata(connection: sqlite3.Connection) -> None:
    asha = _user(connection, "asha@example.edu")
    ravi = _user(connection, "ravi@example.edu")
    db.record_audit_event(
        connection,
        actor=f"user:{asha}",
        action="draft.approved",
        outcome="success",
        metadata={"draft_id": 3},
    )
    db.record_audit_event(
        connection,
        actor="system",
        action="email.send_failed",
        outcome="success",
        target_type="email_send",
        target_id="9",
        metadata={"user_id": asha, "error_code": "x"},
    )
    db.record_audit_event(
        connection,
        actor="system",
        action="llm.call",
        outcome="success",
        metadata={"user_id": asha},
    )  # internal: never shown
    db.record_audit_event(
        connection, actor=f"user:{ravi}", action="draft.approved", outcome="success"
    )

    events, following = activity.page(connection, user_id=asha)

    actions = [e.action for e in events]
    assert "draft.approved" in actions and "email.send_failed" in actions
    assert "llm.call" not in actions and following is None
    assert all(not hasattr(e, "metadata") for e in events)
    ravi_events, _ = activity.page(connection, user_id=ravi)
    assert [e.action for e in ravi_events].count("draft.approved") == 1


def test_keyset_paging(connection: sqlite3.Connection) -> None:
    asha = _user(connection, "asha@example.edu")
    for _ in range(activity.PAGE + 5):
        db.record_audit_event(
            connection, actor=f"user:{asha}", action="profile.updated", outcome="success"
        )

    first, cursor = activity.page(connection, user_id=asha)
    second, end = activity.page(connection, user_id=asha, before=cursor)

    assert len(first) == activity.PAGE and cursor == first[-1].id
    assert end is None and {e.id for e in first}.isdisjoint({e.id for e in second})
    assert len(first) + len(second) >= activity.PAGE + 5


def test_a_deleted_account_leaves_pseudonymous_rows(connection: sqlite3.Connection) -> None:
    asha = _user(connection, "asha@example.edu")
    db.record_audit_event(
        connection, actor=f"user:{asha}", action="profile.updated", outcome="success"
    )
    connection.execute("DELETE FROM users WHERE id = ?", (asha,))

    row = connection.execute(
        "SELECT actor, subject_user_id FROM audit_events WHERE action = 'profile.updated'"
    ).fetchone()
    assert row[0] == f"user:{asha}" and row[1] is None
    # A new event naming a user that no longer exists is not linked.
    db.record_audit_event(connection, actor=f"user:{asha}", action="x.y", outcome="success")
    assert (
        connection.execute(
            "SELECT subject_user_id FROM audit_events WHERE action = 'x.y'"
        ).fetchone()[0]
        is None
    )


def test_migration_35_backfills_earlier_events(tmp_path: Path) -> None:
    with db.session(tmp_path / "old.db") as connection:
        db.apply_migrations(connection, db.MIGRATIONS[:34])
        connection.execute("INSERT INTO users (created_at) VALUES ('t')")
        asha = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
        rows = [
            (f"user:{asha}", "profile.updated", None, None, "{}"),
            ("system", "email.send_failed", "email_send", "4", f'{{"user_id": {asha}}}'),
            ("cli", "plan.granted", "user", str(asha), "{}"),
            ("system", "email_account.needs_reauth", "email_account", "1", "{}"),
            ("user:999", "profile.updated", None, None, "{}"),
        ]
        for actor, action, ttype, tid, meta in rows:
            connection.execute(
                "INSERT INTO audit_events (occurred_at, actor, action, target_type, target_id, "
                "outcome, metadata_json) VALUES ('t', ?, ?, ?, ?, 'success', ?)",
                (actor, action, ttype, tid, meta),
            )

        db.apply_migrations(connection)

        linked = dict(
            connection.execute(
                "SELECT action || ':' || actor, subject_user_id FROM audit_events "
                "WHERE occurred_at = 't'"
            ).fetchall()
        )
        assert linked[f"profile.updated:user:{asha}"] == asha
        assert linked["email.send_failed:system"] == asha
        assert linked["plan.granted:cli"] == asha
        assert linked["email_account.needs_reauth:system"] is None  # a system event, unlinked
        assert linked["profile.updated:user:999"] is None


def test_system_cancels_notify_and_student_ones_do_not(
    connection: sqlite3.Connection,
) -> None:
    """QA m1 on #83, through the worker's finish path."""

    asha = _user(connection, "asha@example.edu")
    connection.execute(
        "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
        "VALUES (?, 'faculty', 1, 't', 't')",
        (asha,),
    )
    draft_id = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
    codes = ("draft_lint_blocked", "recipient_suppressed", "draft_changed", "approval_withdrawn")
    for n, code in enumerate(codes):
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
            "status, send_after, created_at, updated_at) "
            "VALUES (?, ?, 1, 'h', ?, 'sending', 't', 't', 't')",
            (asha, draft_id, f"<c{n}@x>"),
        )
        row = connection.execute("SELECT * FROM email_sends ORDER BY id DESC").fetchone()
        send_worker._finish(
            connection, row, "cancelled", code, send_worker.datetime.now(send_worker.UTC)
        )

    items = notifications.listing(connection, user_id=asha)
    assert [n.kind for n in items] == ["send_cancelled", "send_cancelled"]
    assert all(n.draft_id == draft_id for n in items)  # QA m2: the link opens the draft


def test_the_activity_route(tmp_path: Path) -> None:
    from research_inter_bridge.api import create_app
    from research_inter_bridge.config import Settings
    from tests.test_api_drafts import student

    config = Settings(database_path=tmp_path / "api.db", data_directory=tmp_path / "d")  # type: ignore[call-arg]
    with TestClient(create_app(config)) as client:
        student(client)
        body = client.get("/api/activity").json()
        actions = [e["action"] for e in body["events"]]
        assert "account.registered" in actions and "session.created" in actions
        assert set(body["events"][0]) == {
            "id",
            "action",
            "outcome",
            "occurred_at",
            "target_type",
            "target_id",
        }
        assert body["next_before"] is None
        assert client.get("/api/activity?before=0").status_code == 422
        client.cookies.clear()
        assert client.get("/api/activity").status_code == 401


# --------------------------------------------------------------------------- #
# QA B1 on #85: system events about a student are linked to them
# --------------------------------------------------------------------------- #


def _linkable(call: object) -> tuple[bool, str]:
    import ast

    assert isinstance(call, ast.Call)
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    if "user_id" in kw:
        return True, "user_id"
    actor = kw.get("actor")
    if isinstance(actor, ast.JoinedStr) and actor.values:
        head = actor.values[0]
        if isinstance(head, ast.Constant) and str(head.value).startswith(("user:", "student:")):
            return True, "actor"
    target = kw.get("target_type")
    if isinstance(target, ast.Constant) and (
        target.value == "user" or target.value in db.AUDIT_TARGET_OWNERS
    ):
        return True, "target"
    metadata = kw.get("metadata")
    if isinstance(metadata, ast.Dict):
        keys = {k.value for k in metadata.keys if isinstance(k, ast.Constant)}
        if "user_id" in keys:
            return True, "metadata"
        values = [v for v in metadata.values if isinstance(v, ast.Constant)]
        if any(v.value == "global" for v in values):
            return True, "global"  # a global suppression is about no one student
    return False, ""


def test_every_allowlisted_call_site_can_be_linked_to_its_student() -> None:
    """A static check over the source, so a new call site cannot regress this."""

    import ast

    root = Path(__file__).resolve().parents[1] / "src" / "research_inter_bridge"
    unlinked: list[str] = []
    checked = 0
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "record_audit_event"
            ):
                continue
            action = next((k.value for k in node.keywords if k.arg == "action"), None)
            if isinstance(action, ast.Constant):
                names = [str(action.value)]
            elif isinstance(action, ast.JoinedStr):
                prefix = "".join(str(v.value) for v in action.values if isinstance(v, ast.Constant))
                names = [a for a in activity.ALLOWED if a.startswith(prefix)]
            else:
                continue
            if not set(names) & set(activity.ALLOWED):
                continue
            checked += 1
            ok, _ = _linkable(node)
            if not ok:
                unlinked.append(f"{path.name}:{node.lineno} {names[0]}")
    assert checked >= 20
    assert unlinked == []


def test_reconnect_tracking_loss_and_follow_up_are_linked(tmp_path: Path) -> None:
    from research_inter_bridge import email_accounts, suppression
    from tests.test_followups import prepare, sent
    from tests.test_reply_check import FakeGmail, check, tracked

    with db.session(tmp_path / "e2e.db") as connection:
        db.apply_migrations(connection)
        user, account, _ = tracked(connection, tmp_path)
        email_accounts.mark_needs_reauth(connection, account_id=account)
        connection.execute("UPDATE connected_email_accounts SET needs_reauth = 0")
        gmail = FakeGmail()
        gmail.history = [(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})]
        check(connection, tmp_path, user, account, gmail)
        suppression.add(
            connection, user_id=user, address="prof@uni.example", reason="stop", actor="system"
        )

        subjects = dict(
            connection.execute(
                "SELECT action, subject_user_id FROM audit_events WHERE action IN "
                "('email_account.needs_reauth', 'email_account.reply_tracking_lost', "
                "'suppression.added')"
            ).fetchall()
        )
        assert subjects == {
            "email_account.needs_reauth": user,
            "email_account.reply_tracking_lost": user,
            "suppression.added": user,
        }
        shown = {e.action for e in activity.page(connection, user_id=user)[0]}
        assert "email_account.needs_reauth" in shown

    with db.session(tmp_path / "fu.db") as connection:
        db.apply_migrations(connection)
        base = datetime.now(UTC)
        user, _, _ = sent(connection, tmp_path, base)
        prepare(connection, tmp_path, base + timedelta(days=10))
        row = connection.execute(
            "SELECT subject_user_id FROM audit_events WHERE action = 'follow_up.prepared'"
        ).fetchone()
        assert row[0] == user


def test_a_failed_sign_in_shows_in_activity(tmp_path: Path) -> None:
    """QA n1 on #85: linked through the account, a security signal for the student."""

    from research_inter_bridge.api import create_app
    from research_inter_bridge.config import Settings
    from tests.test_api_drafts import student

    config = Settings(database_path=tmp_path / "api.db", data_directory=tmp_path / "d")  # type: ignore[call-arg]
    with TestClient(create_app(config)) as client:
        student(client)
        client.cookies.clear()
        client.post(
            "/api/auth/login", json={"email": "asha@example.edu", "password": "wrong password!"}
        )
        client.post(
            "/api/auth/login",
            json={"email": "asha@example.edu", "password": "correct horse battery staple"},
        )
        actions = [e["action"] for e in client.get("/api/activity").json()["events"]]
        assert "login.failed" in actions


def test_migration_35_backfills_system_events_from_their_targets(tmp_path: Path) -> None:
    with db.session(tmp_path / "old.db") as connection:
        db.apply_migrations(connection, db.MIGRATIONS[:34])
        connection.execute("INSERT INTO users (created_at) VALUES ('t')")
        asha = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
        connection.execute(
            "INSERT INTO connected_email_accounts (user_id, provider, google_sub, email, "
            "refresh_token_enc, scopes, connected_at, updated_at) "
            "VALUES (?, 'gmail', 'g', 'a@gmail.com', 'x', 's', 't', 't')",
            (asha,),
        )
        account = int(connection.execute("SELECT last_insert_rowid()").fetchone()[0])
        connection.execute(
            "INSERT INTO audit_events (occurred_at, actor, action, target_type, target_id, "
            "outcome, metadata_json) VALUES ('t', 'system', 'email_account.needs_reauth', "
            "'email_account', ?, 'success', '{}')",
            (str(account),),
        )

        db.apply_migrations(connection)

        assert (
            connection.execute(
                "SELECT subject_user_id FROM audit_events "
                "WHERE action = 'email_account.needs_reauth'"
            ).fetchone()[0]
            == asha
        )
