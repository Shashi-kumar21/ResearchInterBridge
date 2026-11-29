"""Phase 10c: the Gmail send client (ADR-028)."""

from __future__ import annotations

import base64
import json
import logging
import socket
import sqlite3
import urllib.error
from collections.abc import Mapping
from pathlib import Path

import pytest

from research_inter_bridge import db, email_accounts, gmail_send
from research_inter_bridge.auth import register
from research_inter_bridge.gmail_oauth import TOKEN_URL
from tests.test_gmail_oauth import KEY, settings

REFRESH = "1//refresh-secret"
ACCESS = "ya29.access-secret"
RAW = b"From: a@gmail.com\r\nTo: b@example.edu\r\nSubject: Hi\r\n\r\nHello\r\n"


class FakeGoogle:
    """Answers the token and send endpoints; records every call."""

    def __init__(
        self,
        token: tuple[int, dict[str, object]] | Exception = (200, {"access_token": ACCESS}),
        send: tuple[int, dict[str, object]] | Exception = (200, {"id": "18c0ffee"}),
    ) -> None:
        self.token = token
        self.send = send
        self.calls: list[tuple[str, bytes, dict[str, str], float]] = []

    def __call__(
        self, url: str, body: bytes, headers: Mapping[str, str], timeout: float
    ) -> tuple[int, dict[str, object]]:
        self.calls.append((url, body, dict(headers), timeout))
        answer = self.token if url == TOKEN_URL else self.send
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("tests must not call Google")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


@pytest.fixture
def account(connection: sqlite3.Connection) -> tuple[int, int]:
    user = register(
        connection,
        email="asha@example.edu",
        password="correct horse battery staple",
        consents=("personal_data", "document_processing"),
    ).user_id
    saved = email_accounts.save_account(
        connection,
        email_accounts.TokenVault(KEY),
        user_id=user,
        google_sub="sub-1",
        email="asha.rao@gmail.com",
        display_name="Asha Rao",
        refresh_token=REFRESH,
        scopes=("https://www.googleapis.com/auth/gmail.send",),
    )
    return user, saved.id


def send(
    connection: sqlite3.Connection, account: tuple[int, int], tmp_path: Path, google: FakeGoogle
) -> str:
    user, account_id = account
    return gmail_send.send(
        connection,
        email_accounts.TokenVault(KEY),
        settings(tmp_path),
        user_id=user,
        account_id=account_id,
        raw=RAW,
        call=google,
    )


def test_a_send_refreshes_in_memory_and_posts_base64url_raw(
    connection: sqlite3.Connection, account: tuple[int, int], tmp_path: Path
) -> None:
    google = FakeGoogle()

    assert send(connection, account, tmp_path, google) == "18c0ffee"

    (token_url, token_body, _, token_timeout), (send_url, send_body, headers, timeout) = (
        google.calls
    )
    assert token_url == TOKEN_URL and b"grant_type=refresh_token" in token_body
    assert token_timeout == gmail_send.TOKEN_TIMEOUT_SECONDS
    assert send_url == gmail_send.SEND_URL and timeout == gmail_send.SEND_TIMEOUT_SECONDS
    assert headers["Authorization"] == f"Bearer {ACCESS}"
    assert base64.urlsafe_b64decode(json.loads(send_body)["raw"]) == RAW
    # The access token is never persisted.
    dump = "\n".join(connection.iterdump())
    assert ACCESS not in dump and REFRESH not in dump


@pytest.mark.parametrize(
    ("token", "code"),
    [
        ((400, {"error": "invalid_grant"}), "gmail_reauth_needed"),
        ((401, {"error": "unauthorized_client"}), "gmail_reauth_needed"),
        ((503, {}), "gmail_unavailable"),
        (gmail_send.TransportError(sent=True), "gmail_unavailable"),
        ((401, {"error": "invalid_client"}), "gmail_service_misconfigured"),
    ],
)
def test_token_refresh_failures_map_to_codes(
    connection: sqlite3.Connection,
    account: tuple[int, int],
    tmp_path: Path,
    token: object,
    code: str,
) -> None:
    google = FakeGoogle(token=token)  # type: ignore[arg-type]

    with pytest.raises(gmail_send.GmailError) as excinfo:
        send(connection, account, tmp_path, google)

    assert excinfo.value.code == code
    assert len(google.calls) == 1  # no send after a failed refresh


@pytest.mark.parametrize(
    ("answer", "code", "retryable"),
    [
        ((429, {}), "gmail_rate_limited", True),
        (
            (403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}),
            "gmail_rate_limited",
            True,
        ),
        (
            (403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}),
            "gmail_reauth_needed",
            False,
        ),
        ((401, {}), "gmail_reauth_needed", False),
        ((400, {"error": {"errors": [{"reason": "invalidArgument"}]}}), "gmail_rejected", False),
        ((500, {}), "gmail_outcome_unknown", False),
        ((503, {}), "gmail_unavailable", True),
        ((403, {"error": {"errors": [{"reason": "forbidden"}]}}), "gmail_rejected", False),
        (
            (
                403,
                {
                    "error": {
                        "status": "PERMISSION_DENIED",
                        "details": [{"reason": "SERVICE_DISABLED"}],
                    }
                },
            ),
            "gmail_service_misconfigured",
            False,
        ),
        (
            (403, {"error": {"errors": [{"reason": "accessNotConfigured"}]}}),
            "gmail_service_misconfigured",
            False,
        ),
        ((200, {}), "gmail_outcome_unknown", False),
        (gmail_send.TransportError(sent=False), "gmail_unavailable", True),
        (gmail_send.TransportError(sent=True), "gmail_outcome_unknown", False),
    ],
)
def test_send_failures_map_to_stable_codes(
    connection: sqlite3.Connection,
    account: tuple[int, int],
    tmp_path: Path,
    answer: object,
    code: str,
    retryable: bool,
) -> None:
    with pytest.raises(gmail_send.GmailError) as excinfo:
        send(connection, account, tmp_path, FakeGoogle(send=answer))  # type: ignore[arg-type]

    assert excinfo.value.code == code
    assert excinfo.value.retryable is retryable


def test_a_reauth_failure_flags_the_account(
    connection: sqlite3.Connection, account: tuple[int, int], tmp_path: Path
) -> None:
    user, account_id = account
    with pytest.raises(gmail_send.GmailError):
        send(connection, account, tmp_path, FakeGoogle(token=(400, {"error": "invalid_grant"})))

    assert email_accounts.get_account(connection, user_id=user, account_id=account_id).needs_reauth


def test_other_failures_do_not_flag_the_account(
    connection: sqlite3.Connection, account: tuple[int, int], tmp_path: Path
) -> None:
    user, account_id = account
    with pytest.raises(gmail_send.GmailError):
        send(connection, account, tmp_path, FakeGoogle(send=(500, {})))

    assert not email_accounts.get_account(
        connection, user_id=user, account_id=account_id
    ).needs_reauth


def test_no_token_or_message_reaches_the_logs(
    connection: sqlite3.Connection,
    account: tuple[int, int],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(gmail_send.GmailError):
        send(connection, account, tmp_path, FakeGoogle(send=(400, {"error": {"message": "bad"}})))
    send(connection, account, tmp_path, FakeGoogle())

    for secret in (REFRESH, ACCESS, "Hello", "b@example.edu", "client-secret"):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("error", "sent"),
    [
        (urllib.error.URLError(socket.gaierror("dns")), False),
        (urllib.error.URLError(ConnectionRefusedError()), False),
        (urllib.error.URLError(TimeoutError()), True),
        (TimeoutError(), True),
        (ConnectionResetError(), True),
    ],
)
def test_the_transport_tells_never_sent_from_maybe_sent(
    monkeypatch: pytest.MonkeyPatch, error: Exception, sent: bool
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(gmail_send.urllib.request, "urlopen", fail)

    with pytest.raises(gmail_send.TransportError) as excinfo:
        gmail_send.http_call(gmail_send.SEND_URL, b"{}", {}, 1.0)

    assert excinfo.value.sent is sent


def test_an_operator_misconfiguration_never_flags_the_students_account(
    connection: sqlite3.Connection,
    account: tuple[int, int],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user, account_id = account
    caplog.set_level(logging.ERROR)

    with pytest.raises(gmail_send.GmailError) as excinfo:
        send(connection, account, tmp_path, FakeGoogle(token=(401, {"error": "invalid_client"})))

    assert excinfo.value.code == "gmail_service_misconfigured"
    assert not email_accounts.get_account(
        connection, user_id=user, account_id=account_id
    ).needs_reauth
    assert "misconfigured" in caplog.text
