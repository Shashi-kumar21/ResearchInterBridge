"""Send one message through the Gmail API (Phase 10c, ADR-028).

Rules enforced here:

* **Access tokens live in memory only.** Each send exchanges the stored
  (encrypted) refresh token for a short-lived access token. That token is
  never stored, logged or returned; it is dropped as soon as the call ends.
* **Stable error codes.** Every failure maps to one :class:`GmailError` code:

  * ``gmail_reauth_needed``: Google refused the refresh token (revoked,
    expired, password changed) or the grant lacks permission. The account is
    flagged ``needs_reauth`` and is never retried.
  * ``gmail_rate_limited``: 429, or 403 with a rate-limit reason. Retryable.
  * ``gmail_unavailable``: 5xx, or a connection that never reached Google.
    Retryable; nothing was sent.
  * ``gmail_outcome_unknown``: the request was sent but no answer came back
    (timeout or reset). Gmail may have sent it, so it is **never** retried
    automatically. The send row becomes ``unknown`` (QA point 5).
  * ``gmail_rejected``: any other 4xx (for example a malformed message). Not
    retryable.
* **Nothing secret in logs.** Only status codes and error reasons are logged.
* **The client Message-ID** is set in the message (10b) and stored before the
  call (10a). With the ``gmail.send`` scope alone the API cannot read the
  sent message back, so whether Gmail kept it is not checked here. The
  student-facing copy therefore points to the Gmail Sent folder, not to the
  id (QA n3 on #60).
"""

from __future__ import annotations

import base64
import json
import socket
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping

from . import email_accounts
from .config import Settings
from .email_accounts import TokenVault
from .errors import SendError
from .gmail_oauth import TOKEN_URL
from .logging import get_logger

logger = get_logger(__name__)

SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
TOKEN_TIMEOUT_SECONDS = 10.0
SEND_TIMEOUT_SECONDS = 30.0
RATE_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded"}
)
RETRYABLE = frozenset({"gmail_rate_limited", "gmail_unavailable"})


class GmailError(SendError):
    """A Gmail failure with a stable code; ``retryable`` follows the code."""

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE


class TransportError(Exception):
    """The HTTP call failed without an HTTP status.

    ``sent`` is False only when the connection was never established, so
    nothing can have reached Google.
    """

    def __init__(self, *, sent: bool) -> None:
        super().__init__("transport failure")
        self.sent = sent


#: ``call(url, body, headers, timeout) -> (status, json_body)``; injectable for tests.
HttpCall = Callable[[str, bytes, Mapping[str, str], float], tuple[int, dict[str, object]]]


def http_call(
    url: str, body: bytes, headers: Mapping[str, str], timeout: float
) -> tuple[int, dict[str, object]]:
    """POST over TLS with a timeout. Bodies and headers are never logged."""

    request = urllib.request.Request(  # noqa: S310 - fixed https endpoints only
        url, data=body, method="POST", headers=dict(headers)
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return int(response.status), _json(response.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), _json(exc.read())
    except urllib.error.URLError as exc:
        # DNS failure or refused connection: the request never left.
        never_sent = isinstance(exc.reason, socket.gaierror | ConnectionRefusedError)
        raise TransportError(sent=not never_sent) from None
    except (TimeoutError, ConnectionError, OSError):
        raise TransportError(sent=True) from None


def _json(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _reasons(payload: Mapping[str, object]) -> set[str]:
    error = payload.get("error")
    if isinstance(error, str):  # the OAuth token endpoint: {"error": "invalid_grant"}
        return {error}
    if not isinstance(error, dict):
        return set()
    found = {str(error.get("status", ""))}
    for item in error.get("errors") or []:
        if isinstance(item, dict) and item.get("reason"):
            found.add(str(item["reason"]))
    return found - {""}


def access_token(refresh_token: str, settings: Settings, *, call: HttpCall | None = None) -> str:
    """A fresh access token, held in memory by the caller for this send only."""

    form = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": settings.google_client_id or "",
            "client_secret": settings.google_client_secret or "",
        }
    ).encode("ascii")
    try:
        status, payload = (call or http_call)(
            TOKEN_URL,
            form,
            {"Content-Type": "application/x-www-form-urlencoded"},
            TOKEN_TIMEOUT_SECONDS,
        )
    except TransportError as exc:
        # A token request has no side effect, so it is safe to retry either way.
        raise GmailError("Google could not be reached.", code="gmail_unavailable") from exc
    token = payload.get("access_token")
    if status == 200 and isinstance(token, str) and token:
        return token
    reasons = _reasons(payload)
    logger.warning("gmail token refresh failed status=%s reasons=%s", status, sorted(reasons))
    if status in (400, 401) and reasons & {"invalid_grant", "unauthorized_client"}:
        raise GmailError(
            "Google no longer accepts this account's connection; reconnect it.",
            code="gmail_reauth_needed",
        )
    if status >= 500 or status == 429:
        raise GmailError("Google is not answering right now.", code="gmail_unavailable")
    raise GmailError("Google refused the sign-in for this account.", code="gmail_reauth_needed")


def send_raw(token: str, raw: bytes, *, call: HttpCall | None = None) -> str:
    """Send an RFC 5322 message; returns Gmail's message id."""

    body = json.dumps({"raw": base64.urlsafe_b64encode(raw).decode("ascii")}).encode("ascii")
    try:
        status, payload = (call or http_call)(
            SEND_URL,
            body,
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            SEND_TIMEOUT_SECONDS,
        )
    except TransportError as exc:
        if not exc.sent:
            raise GmailError("Google could not be reached.", code="gmail_unavailable") from exc
        raise GmailError(
            "the connection to Gmail dropped after the email was handed over; it may have "
            "been sent.",
            code="gmail_outcome_unknown",
        ) from exc
    message_id = payload.get("id")
    if status == 200 and isinstance(message_id, str) and message_id:
        return message_id
    reasons = _reasons(payload)
    logger.warning("gmail send failed status=%s reasons=%s", status, sorted(reasons))
    if status == 200:
        raise GmailError(
            "Gmail accepted the email but returned no id; it may have been sent.",
            code="gmail_outcome_unknown",
        )
    if status == 429 or (status == 403 and reasons & RATE_REASONS):
        raise GmailError("Gmail's sending limit was reached; try later.", code="gmail_rate_limited")
    if status in (401, 403):
        raise GmailError(
            "Gmail refused this account's permission; reconnect it.", code="gmail_reauth_needed"
        )
    if status >= 500:
        raise GmailError("Gmail is not answering right now.", code="gmail_unavailable")
    raise GmailError("Gmail rejected this email.", code="gmail_rejected")


def send(
    connection: sqlite3.Connection,
    vault: TokenVault,
    settings: Settings,
    *,
    user_id: int,
    account_id: int,
    raw: bytes,
    call: HttpCall | None = None,
) -> str:
    """Refresh a token in memory, send, and flag the account on a reauth failure."""

    refresh = email_accounts.refresh_token(
        connection, vault, user_id=user_id, account_id=account_id
    )
    try:
        token = access_token(refresh, settings, call=call)
        return send_raw(token, raw, call=call)
    except GmailError as exc:
        if exc.code == "gmail_reauth_needed":
            email_accounts.mark_needs_reauth(connection, account_id=account_id)
        raise
