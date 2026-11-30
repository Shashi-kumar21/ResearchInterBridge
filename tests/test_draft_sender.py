"""Phase 9c: the Gmail account a draft is sent from (ADR-027)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from research_inter_bridge import db, drafts, email_accounts
from research_inter_bridge.errors import EmailAccountError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture, allows loopback
from tests.test_drafts import professor, student

VAULT = email_accounts.TokenVault(Fernet.generate_key().decode())


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def gmail(connection: sqlite3.Connection, user: int, sub: str = "sub-1", **overrides: object):
    values: dict[str, object] = {
        "user_id": user,
        "google_sub": sub,
        "email": f"asha.{sub}@gmail.com",
        "display_name": "Asha Rao",
        "refresh_token": "1//refresh",
        "scopes": ("https://www.googleapis.com/auth/gmail.send",),
    }
    values.update(overrides)
    return email_accounts.save_account(connection, VAULT, **values)  # type: ignore[arg-type]


def codes(connection: sqlite3.Connection, user: int, draft_id: int, **kwargs: object) -> set[str]:
    return {
        f.code
        for f in drafts.lint_draft(connection, user_id=user, draft_id=draft_id, **kwargs)  # type: ignore[arg-type]
    }


def test_the_only_connected_account_is_the_default_sender(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    none_yet = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    assert none_yet.current.sender_account_id is None

    account = gmail(connection, user)
    regenerated = drafts.generate(connection, user_id=user, faculty_id=faculty_id)

    assert regenerated.current.sender_account_id == account.id


def test_with_several_accounts_the_student_chooses_and_regenerating_keeps_the_choice(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    gmail(connection, user, "sub-1")
    second = gmail(connection, user, "sub-2")

    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    assert draft.current.sender_account_id is None

    chosen = drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=second.id)
    assert chosen.current.sender_account_id == second.id
    assert chosen.current.version_no == draft.current.version_no + 1

    again = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    edited = drafts.edit(
        connection, user_id=user, draft_id=draft.id, subject="Hi", body=again.current.body
    )
    assert again.current.sender_account_id == second.id
    assert edited.current.sender_account_id == second.id

    # Choosing the same account again is a no-op, not a new version.
    same = drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=second.id)
    assert same.current.version_no == edited.current.version_no


def test_only_the_students_own_accounts_can_be_chosen(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    other = student(connection, tmp_path, email="ravi@example.edu")
    theirs = gmail(connection, other, "sub-other")
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)

    with pytest.raises(EmailAccountError) as excinfo:
        drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=theirs.id)

    assert excinfo.value.code == "email_account_missing"
    assert drafts.get_draft(connection, user_id=user, draft_id=draft.id).current.version_no == 1


def test_the_sender_is_part_of_the_approved_content(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    first = gmail(connection, user, "sub-1")
    second = gmail(connection, user, "sub-2")
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    draft = drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=first.id)
    approved = drafts.approve(
        connection,
        user_id=user,
        draft_id=draft.id,
        version_no=draft.current.version_no,
        require_sender=True,
    )
    assert approved.approval is not None
    v = approved.current
    assert approved.approval.content_sha256 == drafts.content_hash(
        v.subject, v.body, v.recipient, v.cv_version_id, first.id
    )
    assert drafts.content_hash(
        v.subject, v.body, v.recipient, v.cv_version_id, first.id
    ) != drafts.content_hash(v.subject, v.body, v.recipient, v.cv_version_id, second.id)

    switched = drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=second.id)
    assert switched.approval is None

    # A direct database change of the sender is caught by the trigger as well.
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft.id,
        version_no=switched.current.version_no,
        require_sender=True,
    )
    with db.transaction(connection):
        connection.execute(
            "UPDATE draft_versions SET sender_account_id = ? WHERE draft_id = ?",
            (first.id, draft.id),
        )
    assert drafts.get_draft(connection, user_id=user, draft_id=draft.id).approval is None


def test_a_draft_without_a_sender_hashes_as_before() -> None:
    assert drafts.content_hash("s", "b", "r", 1) == drafts.content_hash("s", "b", "r", 1, None)


def test_disconnecting_the_sending_account_clears_the_approval(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    account = gmail(connection, user)
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)
    drafts.approve(
        connection,
        user_id=user,
        draft_id=draft.id,
        version_no=draft.current.version_no,
        require_sender=True,
    )

    email_accounts.disconnect(
        connection, VAULT, user_id=user, account_id=account.id, revoke=lambda token: None
    )
    after = drafts.get_draft(connection, user_id=user, draft_id=draft.id)

    assert after.approval is None
    assert after.current.sender_account_id is None
    assert "sender_missing" in codes(connection, user, draft.id, require_sender=True)


def test_lint_checks_the_real_sender(connection: sqlite3.Connection, tmp_path: Path) -> None:
    faculty_id = professor(connection)
    user = student(connection, tmp_path)
    draft = drafts.generate(connection, user_id=user, faculty_id=faculty_id)

    # Gmail off: no sender needed. Gmail on: a sender must be chosen.
    assert "sender_missing" not in codes(connection, user, draft.id)
    assert "sender_missing" in codes(connection, user, draft.id, require_sender=True)

    noreply = gmail(connection, user, "sub-nr", email="no-reply@gmail.com", display_name=" ")
    drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=noreply.id)
    found = codes(connection, user, draft.id, require_sender=True)
    assert {"sender_noreply", "sender_name_missing"} <= found
    assert "sender_missing" not in found

    with pytest.raises(Exception) as excinfo:
        drafts.approve(
            connection,
            user_id=user,
            draft_id=draft.id,
            version_no=drafts.get_draft(
                connection, user_id=user, draft_id=draft.id
            ).current.version_no,
            require_sender=True,
        )
    assert getattr(excinfo.value, "code", None) == "draft_lint_blocked"

    good = gmail(connection, user, "sub-ok")
    drafts.set_sender(connection, user_id=user, draft_id=draft.id, account_id=good.id)
    assert codes(connection, user, draft.id, require_sender=True) == set()


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def test_the_sender_route_and_draft_output(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from research_inter_bridge.api import create_app
    from tests import test_api_drafts as api_drafts
    from tests.test_gmail_oauth import KEY, settings

    config = settings(tmp_path)
    vault = email_accounts.TokenVault(KEY)
    professor_id = api_drafts.seed_professor(config)
    with TestClient(create_app(config)) as client:
        api_drafts.student(client)
        draft = api_drafts.new_draft(client, professor_id)
        # Gmail is on: no account yet, so approval is blocked by sender_missing.
        assert "sender_missing" in {f["code"] for f in draft["lint"]}
        refused = client.post(f"/api/drafts/{draft['id']}/approve", json={"version_no": 1})
        assert refused.status_code == 409

        with db.session(config.database_path) as connection:
            user = connection.execute("SELECT id FROM users").fetchone()[0]
            account = email_accounts.save_account(
                connection,
                vault,
                user_id=user,
                google_sub="sub-1",
                email="asha.rao@gmail.com",
                display_name="Asha Rao",
                refresh_token="1//refresh",
                scopes=("https://www.googleapis.com/auth/gmail.send",),
            )

        chosen = client.put(f"/api/drafts/{draft['id']}/sender", json={"account_id": account.id})
        assert chosen.status_code == 200, chosen.text
        body = chosen.json()
        assert body["current"]["sender_account_id"] == account.id
        assert body["current"]["sender_email"] == "asha.rao@gmail.com"
        assert body["history"][-1]["sender_account_id"] is None
        assert "refresh" not in chosen.text
        version = body["current"]["version_no"]
        approved = client.post(f"/api/drafts/{draft['id']}/approve", json={"version_no": version})
        assert approved.status_code == 200, approved.text

        missing = client.put(f"/api/drafts/{draft['id']}/sender", json={"account_id": 999})
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "email_account_missing"
        cleared = client.put(f"/api/drafts/{draft['id']}/sender", json={"account_id": None})
        assert cleared.json()["approval"] is None
        assert cleared.json()["current"]["sender_email"] is None
        assert (
            client.put(f"/api/drafts/{draft['id']}/sender", json={"account_id": 0}).status_code
            == 422
        )
