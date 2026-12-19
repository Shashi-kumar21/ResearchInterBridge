"""Phase 11b: the 15-minute reply check (ADR-031)."""

from __future__ import annotations

import base64
import logging
import sqlite3
import urllib.parse
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from research_inter_bridge import db, email_accounts, gmail_oauth, reply_check
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_gmail_oauth import FakeGoogle as OAuthGoogle
from tests.test_gmail_oauth import begin, finish, id_token
from tests.test_gmail_oauth import settings as gmail_settings
from tests.test_gmail_send import FakeGoogle as TokenGoogle
from tests.test_send_worker import queued

READ = gmail_oauth.SCOPE_READ
NOW = datetime(2027, 1, 6, 10, 0, tzinfo=UTC)


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class FakeGmail:
    """Answers the Gmail read endpoints and records every call (path + params)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, list[str]]]] = []
        self.profile = (200, {"historyId": "1000"})
        self.history: list[tuple[int, dict[str, object]]] = [
            (200, {"historyId": "1010", "history": []})
        ]
        self.messages: dict[str, dict[str, object]] = {}
        self.metadata: dict[str, dict[str, object]] = {}
        self.daemon: list[str] = []

    def __call__(
        self, url: str, headers: Mapping[str, str], timeout: float
    ) -> tuple[int, dict[str, object]]:
        parts = urllib.parse.urlsplit(url)
        path = parts.path.split("/users/me/", 1)[1]
        params = urllib.parse.parse_qs(parts.query)
        self.calls.append((path, params))
        assert headers["Authorization"].startswith("Bearer ")
        if path == "profile":
            return self.profile
        if path == "history":
            return self.history.pop(0) if len(self.history) > 1 else self.history[0]
        if path == "messages":
            return 200, {"messages": [{"id": i} for i in self.daemon]}
        message_id = path.split("/", 1)[1]
        if params.get("format") == ["metadata"]:
            if message_id in self.metadata:
                return 200, self.metadata[message_id]
            return 404, {}
        return 200, self.messages[message_id]

    def full_fetches(self) -> list[str]:
        return [
            p.split("/", 1)[1]
            for p, q in self.calls
            if p.startswith("messages/") and q.get("format") == ["full"]
        ]


def reply(
    message_id: str, thread: str, refs: str, text: str = "Dear Asha, happy to talk."
) -> dict[str, object]:
    return {
        "id": message_id,
        "threadId": thread,
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "References", "value": refs},
                {"name": "From", "value": "jane.doe@cs.example.edu"},
            ],
            "parts": [{"mimeType": "text/plain", "body": {"data": b64(text)}}],
        },
    }


def added(
    *items: tuple[str, str, list[str]], history_id: str = "1010", entry: str = "1005"
) -> tuple[int, dict[str, object]]:
    return 200, {
        "historyId": history_id,
        "history": [
            {
                "id": entry,
                "messagesAdded": [
                    {"message": {"id": m, "threadId": t, "labelIds": labels}}
                    for m, t, labels in items
                ],
            }
        ],
    }


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def tracked(
    connection: sqlite3.Connection, tmp_path: Path, history_id: str | None = "1000"
) -> tuple[int, int, str]:
    """A sent email in thread T1 from an account with reply tracking on."""

    user, _, send = queued(connection, tmp_path, NOW)
    connection.execute(
        "UPDATE email_sends SET status = 'sent', gmail_message_id = 'mSent', "
        "gmail_thread_id = 'T1' WHERE id = ?",
        (send.id,),
    )
    connection.execute(
        "UPDATE connected_email_accounts SET scopes = scopes || ' ' || ?, reply_tracking = 1, "
        "history_id = ?",
        (READ, history_id),
    )
    message_id = connection.execute(
        "SELECT message_id FROM email_sends WHERE id = ?", (send.id,)
    ).fetchone()[0]
    assert send.sender_account_id is not None
    return user, send.sender_account_id, str(message_id)


def check(
    connection: sqlite3.Connection,
    tmp_path: Path,
    user: int,
    account: int,
    gmail: FakeGmail,
    **kw: object,
):
    return reply_check.check_account(
        connection,
        gmail_settings(tmp_path),
        user_id=user,
        account_id=account,
        now=kw.pop("now", NOW),  # type: ignore[arg-type]
        get=gmail,
        call=kw.pop("call", TokenGoogle()),  # type: ignore[arg-type]
    )


def test_the_first_check_only_records_where_to_start(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path, history_id=None)
    gmail = FakeGmail()

    result = check(connection, tmp_path, user, account, gmail)

    assert result.status == "started"
    assert [p for p, _ in gmail.calls] == ["profile"]
    assert (
        connection.execute("SELECT history_id FROM connected_email_accounts").fetchone()[0]
        == "1000"
    )


def test_only_replies_in_our_threads_are_fetched_and_each_once(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, message_id = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [
        added(("m1", "T1", ["INBOX"]), ("m2", "T9", ["INBOX"]), ("mSent", "T1", ["SENT"]))
    ]
    gmail.messages["m1"] = reply("m1", "T1", message_id)

    first = check(connection, tmp_path, user, account, gmail)

    assert (first.processed, first.fetched_full) == (1, 1)
    assert gmail.full_fetches() == ["m1"]  # m2 (other thread) and our own sent copy never fetched
    row = connection.execute(
        "SELECT class, confidence, gmail_thread_id FROM email_replies"
    ).fetchone()
    assert tuple(row) == ("positive", 0.7, "T1")  # "happy to talk" (11c classifier)
    assert (
        connection.execute("SELECT history_id FROM connected_email_accounts").fetchone()[0]
        == "1010"
    )
    assert next(q for p, q in gmail.calls if p == "history")["historyTypes"] == ["messageAdded"]

    again = check(connection, tmp_path, user, account, gmail, now=NOW + timedelta(minutes=20))
    assert again.processed == 0 and gmail.full_fetches() == ["m1"]
    assert connection.execute("SELECT COUNT(*) FROM email_replies").fetchone()[0] == 1


def test_a_message_in_our_thread_that_is_not_a_reply_to_us_is_skipped(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [added(("m3", "T1", ["INBOX"]))]
    gmail.messages["m3"] = reply("m3", "T1", "<someone.else@example.org>")

    result = check(connection, tmp_path, user, account, gmail)

    assert result.processed == 0 and result.skipped == 1
    assert connection.execute("SELECT COUNT(*) FROM email_replies").fetchone()[0] == 0


def test_bounce_reports_are_screened_by_metadata_only(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, message_id = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.daemon = ["d1", "d2"]
    gmail.metadata["d1"] = {"payload": {"headers": [{"name": "References", "value": message_id}]}}
    gmail.metadata["d2"] = {
        "payload": {"headers": [{"name": "References", "value": "<other@x.org>"}]}
    }
    gmail.messages["d1"] = {
        "id": "d1",
        "threadId": "T77",
        "payload": {
            "mimeType": "multipart/report",
            "headers": [],
            "parts": [
                {"mimeType": "message/delivery-status", "body": {"data": b64("Status: 5.1.1")}}
            ],
        },
    }

    result = check(connection, tmp_path, user, account, gmail)

    query = next(q for p, q in gmail.calls if p == "messages")
    assert query["q"] == ["from:(mailer-daemon OR postmaster) newer_than:2d"]
    meta = [
        q
        for p, q in gmail.calls
        if p in ("messages/d1", "messages/d2") and q.get("format") == ["metadata"]
    ]
    assert len(meta) == 2 and all(q["metadataHeaders"] for q in meta)
    assert gmail.full_fetches() == ["d1"]  # d2 never read beyond its headers
    assert result.processed == 1


def test_at_most_one_check_per_account_every_fifteen_minutes(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    tracked(connection, tmp_path)
    gmail = FakeGmail()

    def run(at: datetime) -> int:
        return reply_check.run_due(
            connection, gmail_settings(tmp_path), now=at, get=gmail, call=TokenGoogle()
        )

    assert run(NOW) == 1
    assert run(NOW + timedelta(minutes=14)) == 0
    assert run(NOW + timedelta(minutes=15)) == 1
    assert [p for p, _ in gmail.calls].count("history") == 2


def test_an_expired_cursor_restarts_from_now(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path, history_id="5")
    gmail = FakeGmail()
    gmail.history = [(404, {"error": {"code": 404}})]
    gmail.profile = (200, {"historyId": "2000"})

    result = check(connection, tmp_path, user, account, gmail)

    assert result.status == "restarted" and gmail.full_fetches() == []
    assert (
        connection.execute("SELECT history_id FROM connected_email_accounts").fetchone()[0]
        == "2000"
    )


def test_missing_read_permission_turns_tracking_off_not_reauth(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})]

    result = check(connection, tmp_path, user, account, gmail)

    found = email_accounts.get_account(connection, user_id=user, account_id=account)
    assert result.status == "tracking_lost"
    assert not found.reply_tracking and not found.needs_reauth
    assert (
        connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE action = 'email_account.reply_tracking_lost'"
        ).fetchone()[0]
        == 1
    )


def test_a_refused_token_marks_reauth_and_waits_the_full_interval(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()

    result = check(
        connection,
        tmp_path,
        user,
        account,
        gmail,
        call=TokenGoogle(token=(400, {"error": "invalid_grant"})),
    )

    assert result.status == "error" and gmail.calls == []
    assert email_accounts.get_account(connection, user_id=user, account_id=account).needs_reauth
    assert (
        reply_check.due_accounts(connection, now=NOW + timedelta(minutes=30)) == []
    )  # paused until reconnect


def test_truncated_history_advances_only_as_far_as_read(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reply_check, "MAX_HISTORY_PAGES", 1)
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    status, body = added(("m9", "T9", ["INBOX"]), history_id="9999", entry="1003")
    gmail.history = [(status, {**body, "nextPageToken": "p2"})]

    check(connection, tmp_path, user, account, gmail)

    assert (
        connection.execute("SELECT history_id FROM connected_email_accounts").fetchone()[0]
        == "1003"
    )


def test_logs_carry_ids_only(
    connection: sqlite3.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    user, account, message_id = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [added(("m1", "T1", ["INBOX"]))]
    gmail.messages["m1"] = reply("m1", "T1", message_id, text="Secret body text")
    check(connection, tmp_path, user, account, gmail)
    gmail.history = [(500, {})]
    check(connection, tmp_path, user, account, gmail, now=NOW + timedelta(minutes=20))

    for secret in ("Secret body text", "jane.doe@cs.example.edu", message_id, "ya29"):
        assert secret not in caplog.text


def test_the_sweep_deletes_replies_older_than_a_year(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, _ = tracked(connection, tmp_path)
    for message_id, received in (
        ("old", NOW - timedelta(days=400)),
        ("new", NOW - timedelta(days=10)),
    ):
        connection.execute(
            "INSERT INTO email_replies (user_id, gmail_message_id, class, confidence, received_at, "
            "created_at) "
            "VALUES (?, ?, 'neutral', 0.7, ?, ?)",
            (user, message_id, received.isoformat(), received.isoformat()),
        )

    assert reply_check.sweep(connection, now=NOW) == 1
    assert [r[0] for r in connection.execute("SELECT gmail_message_id FROM email_replies")] == [
        "new"
    ]


# --------------------------------------------------------------------------- #
# QA n1 / n2 on #75
# --------------------------------------------------------------------------- #


def oauth_user(connection: sqlite3.Connection) -> int:
    from research_inter_bridge.auth import register

    return register(
        connection,
        email="asha@example.edu",
        password="correct horse battery staple",
        consents=("personal_data", "document_processing"),
    ).user_id


def test_a_send_reconnect_accepts_an_existing_read_grant_for_the_same_account(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = oauth_user(connection)
    google = OAuthGoogle(scope=f"openid {gmail_oauth.SCOPE_SEND} {READ}")
    first_query = begin(connection, user, tmp_path)
    account = finish(connection, user, tmp_path, OAuthGoogle(), state=first_query["state"])
    query = begin(connection, user, tmp_path, purpose="read", account_id=account.id)
    finish(connection, user, tmp_path, google, state=query["state"])

    reconnect = begin(connection, user, tmp_path)
    again = finish(connection, user, tmp_path, google, state=reconnect["state"])

    assert again.reply_tracking and again.can_read
    assert not [c for c in google.calls if c[0] == gmail_oauth.REVOKE_URL]

    send_only = begin(connection, user, tmp_path)
    after = finish(connection, user, tmp_path, OAuthGoogle(), state=send_only["state"])
    assert not after.reply_tracking  # the new grant no longer reads


def test_a_wrong_account_read_grant_is_revoked(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user = oauth_user(connection)
    first = begin(connection, user, tmp_path)
    account = finish(connection, user, tmp_path, OAuthGoogle(), state=first["state"])
    google = OAuthGoogle(
        scope=f"openid {gmail_oauth.SCOPE_SEND} {READ}", id_token=id_token(sub="other")
    )
    query = begin(connection, user, tmp_path, purpose="read", account_id=account.id)

    with pytest.raises(email_accounts.EmailAccountError):
        finish(connection, user, tmp_path, google, state=query["state"])

    assert [c[0] for c in google.calls].count(gmail_oauth.REVOKE_URL) == 1


# --------------------------------------------------------------------------- #
# QA B1 / n2 on #76: Gmail may rewrite our Message-ID
# --------------------------------------------------------------------------- #

REWRITTEN = "<CAG+gmail.rewritten.id@mail.gmail.com>"


def test_the_sent_message_id_is_read_back_and_replies_match_it(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, client_id = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.metadata["mSent"] = {"payload": {"headers": [{"name": "Message-ID", "value": REWRITTEN}]}}
    gmail.history = [added(("m1", "T1", ["INBOX"]))]
    gmail.messages["m1"] = reply("m1", "T1", REWRITTEN)  # references only Gmail's id

    result = check(connection, tmp_path, user, account, gmail)

    assert connection.execute("SELECT rfc_message_id FROM email_sends").fetchone()[0] == REWRITTEN
    lookup = next(q for p, q in gmail.calls if p == "messages/mSent")
    assert lookup == {"format": ["metadata"], "metadataHeaders": ["Message-ID"]}
    assert result.processed == 1 and client_id != REWRITTEN

    # Read back once only.
    check(connection, tmp_path, user, account, gmail, now=NOW + timedelta(minutes=20))
    assert [p for p, _ in gmail.calls].count("messages/mSent") == 1


def test_a_failed_read_back_keeps_the_reply_for_the_next_check(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """QA R1b on #78: a reply citing only Gmail's id is not skipped while ours is unknown."""

    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.metadata["mSent"] = {"payload": {"headers": [{"name": "Message-ID", "value": REWRITTEN}]}}
    gmail.history = [added(("m1", "T1", ["INBOX"]))]
    gmail.messages["m1"] = reply("m1", "T1", REWRITTEN)
    real = gmail.__call__
    fails = {"n": 1}

    def flaky(url, headers, timeout):  # type: ignore[no-untyped-def]
        if "messages/mSent" in url and fails["n"]:
            fails["n"] -= 1
            return 503, {}
        return real(url, headers, timeout)

    first = check(connection, tmp_path, user, account, flaky)  # type: ignore[arg-type]
    row = connection.execute(
        "SELECT history_id, reply_ok_at FROM connected_email_accounts WHERE id = ?", (account,)
    ).fetchone()
    assert first.status == "incomplete" and first.processed == 0
    assert row["reply_ok_at"] is None or row["reply_ok_at"] < NOW.isoformat()
    assert row["history_id"] == "1000"

    second = check(connection, tmp_path, user, account, flaky, now=NOW + timedelta(minutes=20))  # type: ignore[arg-type]
    assert second.processed == 1
    assert connection.execute("SELECT COUNT(*) FROM email_replies").fetchone()[0] == 1


def test_a_bounce_outside_the_thread_matches_the_rewritten_id(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.metadata["mSent"] = {"payload": {"headers": [{"name": "Message-ID", "value": REWRITTEN}]}}
    gmail.daemon = ["d1"]
    gmail.metadata["d1"] = {"payload": {"headers": [{"name": "In-Reply-To", "value": REWRITTEN}]}}
    gmail.messages["d1"] = {
        "id": "d1",
        "threadId": "T5",
        "payload": {"mimeType": "multipart/report", "headers": []},
    }

    result = check(connection, tmp_path, user, account, gmail)

    assert result.processed == 1 and gmail.full_fetches() == ["d1"]


def test_an_in_thread_reply_without_references_is_still_accepted(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()
    gmail.history = [added(("m4", "T1", ["INBOX"]))]
    message = reply("m4", "T1", "")
    message["payload"]["headers"] = []  # type: ignore[index]
    gmail.messages["m4"] = message

    result = check(connection, tmp_path, user, account, gmail)

    assert result.processed == 1


def test_a_deleted_sent_copy_is_not_looked_up_on_every_check(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """QA nit on #76: a read-back 404 stores an empty sentinel."""

    user, account, _ = tracked(connection, tmp_path)
    gmail = FakeGmail()  # no metadata for mSent: 404

    check(connection, tmp_path, user, account, gmail)
    check(connection, tmp_path, user, account, gmail, now=NOW + timedelta(minutes=20))

    assert connection.execute("SELECT rfc_message_id FROM email_sends").fetchone()[0] == ""
    assert [p for p, _ in gmail.calls].count("messages/mSent") == 1
