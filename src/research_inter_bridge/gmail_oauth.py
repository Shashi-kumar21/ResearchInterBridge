"""Gmail OAuth: start, callback and revoke (Phase 9b, ADR-027).

Rules enforced here:

* **PKCE S256 and single-use state.** Each start stores a hash of a random
  ``state`` and the encrypted ``code_verifier``, bound to the user and to a hash
  of their session cookie, for :data:`STATE_TTL`. The callback consumes the row
  (it is deleted whether the flow succeeds or not) and refuses a state that is
  unknown, expired, or started by another user or session.
* **Exact redirect URIs.** Only a URI in ``RIB_GOOGLE_REDIRECT_URIS`` is used,
  and the token exchange sends the same one back.
* **Least privilege.** Only ``gmail.send`` plus ``openid email`` is requested.
  A grant that lacks ``gmail.send`` or contains any other scope is refused.
* **Verified identity.** The ``id_token`` comes straight from Google's token
  endpoint over TLS (OIDC Core §3.1.3.7). Its ``aud``, ``iss``, ``sub`` and
  ``email_verified`` are checked.
* **No secrets in logs or redirects.** Codes and tokens are never logged; the
  browser is redirected with a short status code only.
* **Revoke** posts the token in the request body with a short timeout.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import db, email_accounts
from .config import Settings
from .email_accounts import ConnectedAccount, TokenVault
from .errors import EmailAccountError
from .logging import get_logger

logger = get_logger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a secret
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SCOPE_SEND = "https://www.googleapis.com/auth/gmail.send"
REQUESTED_SCOPES = ("openid", "email", SCOPE_SEND)
#: Reply tracking (ADR-031): requested only when the student opts in, through
#: incremental consent, on top of the send-only grant.
SCOPE_READ = "https://www.googleapis.com/auth/gmail.readonly"
#: Google may echo these identity scopes in addition to the requested ones.
ALLOWED_SCOPES = frozenset({*REQUESTED_SCOPES, "https://www.googleapis.com/auth/userinfo.email"})
#: Never anything wider than send + read-only + identity (QA on #74).
READ_ALLOWED_SCOPES = frozenset({*ALLOWED_SCOPES, SCOPE_READ})
ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
STATE_TTL = timedelta(minutes=10)
HTTP_TIMEOUT_SECONDS = 10.0
REVOKE_TIMEOUT_SECONDS = 5.0

#: ``post(url, form, timeout) -> (status, json_body)``; injectable for tests.
HttpPost = Callable[[str, Mapping[str, str], float], tuple[int, dict[str, object]]]


@dataclass(frozen=True, slots=True)
class OAuthStart:
    authorization_url: str


def session_hash(session_token: str) -> str:
    return hashlib.sha256(session_token.encode("utf-8")).hexdigest()


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def start(
    connection: sqlite3.Connection,
    vault: TokenVault,
    settings: Settings,
    *,
    user_id: int,
    session_token: str,
    redirect_uri: str | None = None,
    now: datetime | None = None,
    purpose: str = "send",
    account_id: int | None = None,
) -> OAuthStart:
    """Begin a connection: store single-use state and PKCE, return Google's URL."""

    moment = now or datetime.now(UTC)
    uri = redirect_uri or settings.google_redirect_uris[0]
    if uri not in settings.google_redirect_uris:
        raise EmailAccountError(
            "that redirect URI is not registered for this server.", code="oauth_redirect_invalid"
        )
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    with db.transaction(connection):
        connection.execute("DELETE FROM oauth_states WHERE expires_at <= ?", (moment.isoformat(),))
        connection.execute(
            "INSERT INTO oauth_states (state_hash, user_id, session_hash, verifier_enc, "
            "redirect_uri, expires_at, purpose, account_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _sha(state),
                user_id,
                session_hash(session_token),
                vault.encrypt(verifier),
                uri,
                (moment + STATE_TTL).isoformat(),
                purpose,
                account_id,
            ),
        )
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": settings.google_client_id or "",
            "redirect_uri": uri,
            "scope": " ".join(
                (*REQUESTED_SCOPES, SCOPE_READ) if purpose == "read" else REQUESTED_SCOPES
            ),
            "state": state,
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            # Incremental consent keeps the send grant when adding read access.
            **({"include_granted_scopes": "true"} if purpose == "read" else {}),
        }
    )
    return OAuthStart(authorization_url=f"{AUTH_URL}?{query}")


def purpose_of(connection: sqlite3.Connection, state: str | None) -> str:
    """Which flow a state belongs to ('send' or 'read'), without consuming it."""

    if not state:
        return "send"
    row = connection.execute(
        "SELECT purpose FROM oauth_states WHERE state_hash = ?", (_sha(state),)
    ).fetchone()
    return "send" if row is None else str(row[0])


def callback(
    connection: sqlite3.Connection,
    vault: TokenVault,
    settings: Settings,
    *,
    user_id: int,
    session_token: str,
    state: str | None,
    code: str | None,
    error: str | None,
    post: HttpPost | None = None,
    now: datetime | None = None,
) -> ConnectedAccount:
    """Finish a connection. Every failure raises with a stable, secret-free code."""

    moment = now or datetime.now(UTC)
    if not state:
        raise EmailAccountError("the sign-in response had no state.", code="oauth_state_invalid")
    with db.transaction(connection):
        row = connection.execute(
            "SELECT * FROM oauth_states WHERE state_hash = ?", (_sha(state),)
        ).fetchone()
        connection.execute("DELETE FROM oauth_states WHERE state_hash = ?", (_sha(state),))
    if (
        row is None
        or int(row["user_id"]) != user_id
        or row["session_hash"] != session_hash(session_token)
        or row["expires_at"] <= moment.isoformat()
    ):
        raise EmailAccountError(
            "this sign-in link expired or belongs to another session; start again.",
            code="oauth_state_invalid",
        )
    if error:
        code_name = "oauth_denied" if error == "access_denied" else "oauth_failed"
        raise EmailAccountError(
            "Google sign-in was cancelled."
            if code_name == "oauth_denied"
            else "Google sign-in failed.",
            code=code_name,
        )
    if not code:
        raise EmailAccountError("the sign-in response had no code.", code="oauth_failed")

    status, payload = (post or http_post)(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": settings.google_client_id or "",
            "client_secret": settings.google_client_secret or "",
            "redirect_uri": str(row["redirect_uri"]),
            "code_verifier": vault.decrypt(str(row["verifier_enc"])),
        },
        HTTP_TIMEOUT_SECONDS,
    )
    if status != 200:
        logger.warning("google token exchange failed status=%s", status)
        raise EmailAccountError(
            "Google did not accept the sign-in; try again.", code="oauth_failed"
        )

    granted = frozenset(str(payload.get("scope", "")).split())
    refresh = payload.get("refresh_token")
    reading = str(row["purpose"]) == "read"
    try:
        if not isinstance(refresh, str) or not refresh:
            raise EmailAccountError(
                "Google did not return a long-lived token; remove the app's access in your "
                "Google account and connect again.",
                code="oauth_failed",
            )
        claims = _id_token_claims(payload.get("id_token"), settings)
        # A send-flow reconnect of an account that already granted read access
        # may come back with gmail.readonly too; accept it for the same Google
        # account instead of refusing (and revoking) the whole grant (QA n2 on #75).
        already_reads = (
            connection.execute(
                "SELECT 1 FROM connected_email_accounts WHERE user_id = ? AND google_sub = ? "
                "AND (' ' || scopes || ' ') LIKE ?",
                (user_id, claims["sub"], f"% {SCOPE_READ} %"),
            ).fetchone()
            is not None
        )
        allowed = READ_ALLOWED_SCOPES if reading or already_reads else ALLOWED_SCOPES
        if SCOPE_SEND not in granted or not granted <= allowed:
            raise EmailAccountError(
                "the Gmail permission granted is not 'send email only'; connect again and "
                "allow sending.",
                code="oauth_scope_invalid",
            )
        if reading and SCOPE_READ not in granted:
            raise EmailAccountError(
                "Google did not grant read access, so reply tracking stays off.",
                code="oauth_read_not_granted",
            )
    except EmailAccountError:
        # Never leave a grant we refused alive at Google (QA n1 on #57). Not for
        # the read flow: a revoke drops the whole grant, so it would also cut
        # off sending from an account that works (QA B1 on #74).
        if not reading:
            _revoke_issued(payload, post)
        raise
    if reading:
        expected = connection.execute(
            "SELECT google_sub FROM connected_email_accounts WHERE id = ? AND user_id = ?",
            (row["account_id"], user_id),
        ).fetchone()
        if expected is None or str(expected[0]) != claims["sub"]:
            # The new token belongs to another Google account, so revoking it
            # cannot touch the connected one (QA n1 on #75).
            _revoke_issued(payload, post)
            raise EmailAccountError(
                "you signed in with a different Google account; use the account you are "
                "turning reply tracking on for.",
                code="oauth_wrong_account",
            )
    expires_in = payload.get("expires_in")
    expires_at = (
        (moment + timedelta(seconds=int(expires_in))).isoformat()
        if isinstance(expires_in, int)
        else None
    )
    saved = email_accounts.save_account(
        connection,
        vault,
        user_id=user_id,
        google_sub=claims["sub"],
        email=claims["email"],
        display_name=claims.get("name"),
        refresh_token=refresh,
        scopes=tuple(sorted(granted)),
        token_expires_at=expires_at,
    )
    if reading:
        return email_accounts.set_reply_tracking(
            connection, user_id=user_id, account_id=saved.id, enabled=True
        )
    if SCOPE_READ not in granted and saved.reply_tracking:
        # The new grant no longer reads: tracking cannot continue.
        return email_accounts.set_reply_tracking(
            connection, user_id=user_id, account_id=saved.id, enabled=False
        )
    return saved


def _revoke_issued(payload: Mapping[str, object], post: HttpPost | None) -> None:
    """Best-effort revoke of tokens from a refused grant; logs the error type only."""

    # Revoking the refresh token also revokes its access token; else revoke the access token.
    for key in ("refresh_token", "access_token"):
        token = payload.get(key)
        if isinstance(token, str) and token:
            try:
                revoke(token, post=post)
            except Exception as exc:  # noqa: BLE001 - the refusal itself must still be raised
                logger.warning("refused grant revoke failed error=%s", type(exc).__name__)
            return


def revoke(token: str, *, post: HttpPost | None = None) -> None:
    """Ask Google to revoke a token; the token goes in the POST body, never the URL."""

    status, _ = (post or http_post)(REVOKE_URL, {"token": token}, REVOKE_TIMEOUT_SECONDS)
    # 400 "invalid_token" means it is already revoked or expired: nothing to do.
    if status not in (200, 400):
        raise OSError(f"revoke returned HTTP {status}")


def http_post(url: str, form: Mapping[str, str], timeout: float) -> tuple[int, dict[str, object]]:
    """A form-encoded POST over TLS with a timeout. Bodies are never logged."""

    data = urllib.parse.urlencode(form).encode("ascii")
    request = urllib.request.Request(  # noqa: S310 - fixed https endpoints only
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return int(response.status), _json(response.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), _json(exc.read())


def _json(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _id_token_claims(token: object, settings: Settings) -> dict[str, str]:
    """Claims of an id_token received directly from Google's token endpoint."""

    if not isinstance(token, str) or token.count(".") != 2:
        raise EmailAccountError("Google did not identify the account.", code="oauth_failed")
    body = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError) as exc:
        raise EmailAccountError(
            "Google did not identify the account.", code="oauth_failed"
        ) from exc
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if (
        settings.google_client_id not in audiences
        or claims.get("iss") not in ISSUERS
        or not claims.get("sub")
        or not claims.get("email")
    ):
        raise EmailAccountError("Google did not identify the account.", code="oauth_failed")
    if claims.get("email_verified") is not True and claims.get("email_verified") != "true":
        raise EmailAccountError(
            "that Google account's email address is not verified.", code="oauth_email_unverified"
        )
    out = {"sub": str(claims["sub"]), "email": str(claims["email"])}
    if isinstance(claims.get("name"), str):
        out["name"] = claims["name"]
    return out
