"""Phase 9b: Gmail OAuth with PKCE, single-use state and revoke (ADR-027)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import sqlite3
import urllib.parse
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from research_inter_bridge import db, email_accounts, gmail_oauth, ratelimit
from research_inter_bridge.api import create_app
from research_inter_bridge.auth import register
from research_inter_bridge.config import Settings
from research_inter_bridge.errors import EmailAccountError

KEY = Fernet.generate_key().decode()
CLIENT_ID = "client-id.apps.googleusercontent.com"
REDIRECT = "http://localhost:8000/api/email-accounts/google/callback"
RETURN = "http://localhost:3000/accounts"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SESSION = "session-cookie-token"
CODE = "4/0AX4-authorization-code"
REFRESH = "1//refresh-token-secret"


def settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_path": tmp_path / "app.db",
        "data_directory": tmp_path / "data",
        "gmail_enabled": True,
        "token_key": KEY,
        "google_client_id": CLIENT_ID,
        "google_client_secret": "client-secret",
        "google_redirect_uris": (REDIRECT,),
        "gmail_return_url": RETURN,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def id_token(**claims: object) -> str:
    body = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-sub-1",
        "email": "asha.rao@gmail.com",
        "email_verified": True,
        "name": "Asha Rao",
        **claims,
    }

    def seg(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{seg({'alg': 'RS256'})}.{seg(body)}.signature"


class FakeGoogle:
    """Records every POST; answers like Google's token and revoke endpoints."""

    def __init__(self, token_status: int = 200, **token_overrides: object) -> None:
        self.calls: list[tuple[str, dict[str, str], float]] = []
        self.token_status = token_status
        self.token_body: dict[str, object] = {
            "access_token": "ya29.access",
            "refresh_token": REFRESH,
            "expires_in": 3599,
            "scope": f"openid {gmail_oauth.SCOPE_SEND} https://www.googleapis.com/auth/userinfo.email",
            "id_token": id_token(),
            **token_overrides,
        }
        self.revoke_status = 200

    def __call__(
        self, url: str, form: Mapping[str, str], timeout: float
    ) -> tuple[int, dict[str, object]]:
        self.calls.append((url, dict(form), timeout))
        if url == gmail_oauth.TOKEN_URL:
            return self.token_status, self.token_body
        return self.revoke_status, {}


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


def begin(
    connection: sqlite3.Connection, user: int, tmp_path: Path, **kwargs: object
) -> dict[str, str]:
    started = gmail_oauth.start(
        connection,
        email_accounts.TokenVault(KEY),
        settings(tmp_path),
        user_id=user,
        session_token=kwargs.pop("session", SESSION),  # type: ignore[arg-type]
        now=kwargs.pop("now", NOW),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )
    query = urllib.parse.urlsplit(started.authorization_url).query
    return {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}


def finish(
    connection: sqlite3.Connection, user: int, tmp_path: Path, google: FakeGoogle, **kwargs: object
):
    params = {"session_token": SESSION, "code": CODE, "error": None, "now": NOW, **kwargs}
    return gmail_oauth.callback(
        connection,
        email_accounts.TokenVault(KEY),
        settings(tmp_path),
        user_id=user,
        post=google,
        **params,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------- #
# start
# --------------------------------------------------------------------------- #


def test_start_requests_send_only_with_pkce_and_stores_no_plain_state(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    query = begin(connection, user, tmp_path)

    assert query["scope"] == f"openid email {gmail_oauth.SCOPE_SEND}"
    assert query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == REDIRECT
    assert query["access_type"] == "offline" and query["prompt"] == "consent"
    row = connection.execute("SELECT * FROM oauth_states").fetchone()
    assert row["state_hash"] == hashlib.sha256(query["state"].encode()).hexdigest()
    assert query["state"] not in json.dumps(dict(row))
    verifier = email_accounts.TokenVault(KEY).decrypt(row["verifier_enc"])
    assert gmail_oauth._challenge(verifier) == query["code_challenge"]


def test_an_unregistered_redirect_is_refused(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    with pytest.raises(EmailAccountError) as excinfo:
        begin(connection, user, tmp_path, redirect_uri="https://evil.example/callback")
    assert excinfo.value.code == "oauth_redirect_invalid"


# --------------------------------------------------------------------------- #
# callback
# --------------------------------------------------------------------------- #


def test_a_good_callback_exchanges_with_the_verifier_and_stores_the_account(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    query = begin(connection, user, tmp_path)
    google = FakeGoogle()

    account = finish(connection, user, tmp_path, google, state=query["state"])

    url, form, timeout = google.calls[0]
    assert url == gmail_oauth.TOKEN_URL
    assert form["redirect_uri"] == REDIRECT
    assert gmail_oauth._challenge(form["code_verifier"]) == query["code_challenge"]
    assert timeout == gmail_oauth.HTTP_TIMEOUT_SECONDS
    assert account.email == "asha.rao@gmail.com"
    assert gmail_oauth.SCOPE_SEND in account.scopes
    assert connection.execute("SELECT COUNT(*) FROM oauth_states").fetchone()[0] == 0


def test_a_state_is_single_use(connection: sqlite3.Connection, user: int, tmp_path: Path) -> None:
    query = begin(connection, user, tmp_path)
    finish(connection, user, tmp_path, FakeGoogle(), state=query["state"])

    with pytest.raises(EmailAccountError) as excinfo:
        finish(connection, user, tmp_path, FakeGoogle(), state=query["state"])
    assert excinfo.value.code == "oauth_state_invalid"


@pytest.mark.parametrize(
    "variant", ["other_session", "other_user", "expired", "unknown", "missing"]
)
def test_a_foreign_expired_or_unknown_state_is_refused(
    connection: sqlite3.Connection, user: int, tmp_path: Path, variant: str
) -> None:
    query = begin(connection, user, tmp_path)
    kwargs: dict[str, object] = {"state": query["state"]}
    target_user = user
    if variant == "other_session":
        kwargs["session_token"] = "another-cookie"
    elif variant == "other_user":
        target_user = register(
            connection,
            email="ben@example.edu",
            password="correct horse battery staple",
            consents=("personal_data", "document_processing"),
        ).user_id
    elif variant == "expired":
        kwargs["now"] = NOW + gmail_oauth.STATE_TTL + timedelta(seconds=1)
    elif variant == "unknown":
        kwargs["state"] = "forged-state"
    else:
        kwargs["state"] = None
    google = FakeGoogle()

    with pytest.raises(EmailAccountError) as excinfo:
        finish(connection, target_user, tmp_path, google, **kwargs)

    assert excinfo.value.code == "oauth_state_invalid"
    assert google.calls == []  # never reaches Google


def test_a_denied_consent_is_reported_and_consumes_the_state(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    query = begin(connection, user, tmp_path)

    with pytest.raises(EmailAccountError) as excinfo:
        finish(
            connection,
            user,
            tmp_path,
            FakeGoogle(),
            state=query["state"],
            code=None,
            error="access_denied",
        )

    assert excinfo.value.code == "oauth_denied"
    assert connection.execute("SELECT COUNT(*) FROM oauth_states").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("google", "code"),
    [
        (FakeGoogle(token_status=400), "oauth_failed"),
        (FakeGoogle(scope="openid email"), "oauth_scope_invalid"),
        (
            FakeGoogle(
                scope=f"openid {gmail_oauth.SCOPE_SEND} https://www.googleapis.com/auth/gmail.readonly"
            ),
            "oauth_scope_invalid",
        ),
        (FakeGoogle(refresh_token=None), "oauth_failed"),
        (FakeGoogle(id_token=id_token(aud="someone-else")), "oauth_failed"),
        (FakeGoogle(id_token=id_token(iss="https://evil.example")), "oauth_failed"),
        (FakeGoogle(id_token=id_token(email_verified=False)), "oauth_email_unverified"),
    ],
)
def test_bad_grants_are_refused_with_stable_codes(
    connection: sqlite3.Connection, user: int, tmp_path: Path, google: FakeGoogle, code: str
) -> None:
    query = begin(connection, user, tmp_path)

    with pytest.raises(EmailAccountError) as excinfo:
        finish(connection, user, tmp_path, google, state=query["state"])

    assert excinfo.value.code == code
    assert email_accounts.list_accounts(connection, user_id=user) == ()


def test_no_code_or_token_reaches_the_logs(
    connection: sqlite3.Connection, user: int, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    query = begin(connection, user, tmp_path)
    with pytest.raises(EmailAccountError):
        finish(connection, user, tmp_path, FakeGoogle(token_status=500), state=query["state"])
    query = begin(connection, user, tmp_path)
    finish(connection, user, tmp_path, FakeGoogle(), state=query["state"])

    for secret in (CODE, REFRESH, "ya29.access", query["state"], KEY, "client-secret"):
        assert secret not in caplog.text


# --------------------------------------------------------------------------- #
# revoke
# --------------------------------------------------------------------------- #


def test_revoke_posts_the_token_in_the_body_with_a_short_timeout() -> None:
    google = FakeGoogle()

    gmail_oauth.revoke(REFRESH, post=google)

    url, form, timeout = google.calls[0]
    assert url == gmail_oauth.REVOKE_URL
    assert REFRESH not in url
    assert form == {"token": REFRESH}
    assert timeout == gmail_oauth.REVOKE_TIMEOUT_SECONDS <= 5


def test_an_already_revoked_token_is_fine_and_a_server_error_raises() -> None:
    google = FakeGoogle()
    google.revoke_status = 400
    gmail_oauth.revoke(REFRESH, post=google)

    google.revoke_status = 503
    with pytest.raises(OSError):
        gmail_oauth.revoke(REFRESH, post=google)


# --------------------------------------------------------------------------- #
# HTTP routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, FakeGoogle]]:
    google = FakeGoogle()
    monkeypatch.setattr(gmail_oauth, "http_post", google)
    with TestClient(create_app(settings(tmp_path))) as client:
        assert (
            client.post(
                "/api/auth/register",
                json={
                    "email": "asha@example.edu",
                    "password": "correct horse battery staple",
                    "consents": ["personal_data", "document_processing"],
                },
            ).status_code
            == 201
        )
        yield client, google


def _connect(client: TestClient) -> object:
    url = client.post("/api/email-accounts/google/start").json()["authorization_url"]
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
    return client.get(
        "/api/email-accounts/google/callback",
        params={"state": state, "code": CODE},
        follow_redirects=False,
    )


def test_connect_redirects_back_without_secrets_and_lists_no_token(
    api: tuple[TestClient, FakeGoogle],
) -> None:
    client, _ = api

    response = _connect(client)
    listing = client.get("/api/email-accounts")

    assert response.status_code == 303
    assert response.headers["location"] == f"{RETURN}?gmail=connected"
    body = listing.json()
    assert body["enabled"] is True
    assert [a["email"] for a in body["accounts"]] == ["asha.rao@gmail.com"]
    assert REFRESH not in listing.text and "refresh" not in listing.text


def test_a_denied_consent_redirects_with_a_code_only(api: tuple[TestClient, FakeGoogle]) -> None:
    client, _ = api
    url = client.post("/api/email-accounts/google/start").json()["authorization_url"]
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]

    response = client.get(
        "/api/email-accounts/google/callback",
        params={"state": state, "error": "access_denied"},
        follow_redirects=False,
    )

    assert response.headers["location"] == f"{RETURN}?gmail_error=oauth_denied"


def test_disconnect_revokes_and_account_deletion_revokes_first(
    api: tuple[TestClient, FakeGoogle],
) -> None:
    client, google = api
    _connect(client)
    account = client.get("/api/email-accounts").json()["accounts"][0]["id"]

    assert client.delete(f"/api/email-accounts/{account}").status_code == 204
    assert google.calls[-1] == (
        gmail_oauth.REVOKE_URL,
        {"token": REFRESH},
        gmail_oauth.REVOKE_TIMEOUT_SECONDS,
    )

    # QA n1 on #56: deleting the student's account revokes connected Gmail first.
    _connect(client)
    before = len(google.calls)
    deleted = client.request(
        "DELETE",
        "/api/auth/account",
        json={"password": "correct horse battery staple", "confirm": "DELETE"},
    )
    assert deleted.status_code == 200
    assert google.calls[before][0] == gmail_oauth.REVOKE_URL


def test_gmail_routes_are_off_when_gmail_is_disabled(tmp_path: Path) -> None:
    with TestClient(
        create_app(Settings(database_path=tmp_path / "off.db", data_directory=tmp_path / "d"))
    ) as client:
        client.post(
            "/api/auth/register",
            json={
                "email": "asha@example.edu",
                "password": "correct horse battery staple",
                "consents": ["personal_data", "document_processing"],
            },
        )
        listing = client.get("/api/email-accounts").json()
        start = client.post("/api/email-accounts/google/start")

    assert listing == {"accounts": [], "enabled": False}
    assert start.status_code == 503
    assert start.json()["error"]["code"] == "gmail_disabled"


def test_the_oauth_routes_are_rate_limited(
    api: tuple[TestClient, FakeGoogle], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = api
    monkeypatch.setattr(
        ratelimit,
        "OAUTH_RULE",
        ratelimit.RateLimitRule(name="gmail.oauth", limit=1, window_seconds=600),
    )

    assert client.post("/api/email-accounts/google/start").status_code == 200
    assert client.post("/api/email-accounts/google/start").status_code == 429


# --------------------------------------------------------------------------- #
# Phase 9c: QA n1 / n2 on #57
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "google",
    [
        FakeGoogle(scope="openid email"),
        FakeGoogle(id_token=id_token(aud="someone-else")),
        FakeGoogle(id_token=id_token(email_verified=False)),
    ],
)
def test_a_refused_grant_is_revoked_at_google(
    connection: sqlite3.Connection, user: int, tmp_path: Path, google: FakeGoogle
) -> None:
    query = begin(connection, user, tmp_path)

    with pytest.raises(EmailAccountError):
        finish(connection, user, tmp_path, google, state=query["state"])

    assert google.calls[-1] == (
        gmail_oauth.REVOKE_URL,
        {"token": REFRESH},
        gmail_oauth.REVOKE_TIMEOUT_SECONDS,
    )


def test_a_grant_without_a_refresh_token_revokes_the_access_token(
    connection: sqlite3.Connection, user: int, tmp_path: Path
) -> None:
    google = FakeGoogle(refresh_token=None)
    google.revoke_status = 503  # a failing revoke never hides the real error
    query = begin(connection, user, tmp_path)

    with pytest.raises(EmailAccountError) as excinfo:
        finish(connection, user, tmp_path, google, state=query["state"])

    assert excinfo.value.code == "oauth_failed"
    assert google.calls[-1][:2] == (gmail_oauth.REVOKE_URL, {"token": "ya29.access"})


def test_the_callback_redirects_on_an_expired_session_or_a_rate_limit(
    api: tuple[TestClient, FakeGoogle], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = api
    url = client.post("/api/email-accounts/google/start").json()["authorization_url"]
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]

    monkeypatch.setattr(
        ratelimit,
        "OAUTH_RULE",
        ratelimit.RateLimitRule(name="gmail.oauth", limit=1, window_seconds=600),
    )
    limited = client.get(
        "/api/email-accounts/google/callback",
        params={"state": state, "code": CODE},
        follow_redirects=False,
    )
    assert limited.status_code == 303
    assert limited.headers["location"] == f"{RETURN}?gmail_error=rate_limited"

    client.cookies.clear()
    expired = client.get(
        "/api/email-accounts/google/callback",
        params={"state": state, "code": CODE},
        follow_redirects=False,
    )
    assert expired.status_code == 303
    assert expired.headers["location"] == f"{RETURN}?gmail_error=session_expired"
    client.cookies.set(settings(Path(".")).session_cookie_name, "not-a-live-session")
    forged = client.get(
        "/api/email-accounts/google/callback", params={"state": state}, follow_redirects=False
    )
    assert forged.headers["location"] == f"{RETURN}?gmail_error=session_expired"
