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
  * ``gmail_service_misconfigured``: the operator's Google project is wrong
    (Gmail API disabled, bad client id or secret). Not retryable, logged at
    ERROR, and the student's account is **not** flagged (QA n1 on #62).

  A send that returns HTTP 500 is treated as ``gmail_outcome_unknown``: the
  backend may have processed it. Only 502, 503 and 504 are retried
  (QA n2 on #62).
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
from dataclasses import dataclass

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
#: Operator configuration errors: never blamed on the student's account.
MISCONFIGURED_REASONS = frozenset(
    {"accessNotConfigured", "SERVICE_DISABLED", "invalid_client", "API_KEY_INVALID"}
)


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
    for key in ("errors", "details"):
        for item in error.get(key) or []:
            if isinstance(item, dict) and item.get("reason"):
                found.add(str(item["reason"]))
    return found - {""}


def _misconfigured(status: int, reasons: set[str]) -> GmailError:
    logger.error(
        "gmail service misconfigured status=%s reasons=%s; check the Google Cloud project "
        "(Gmail API enabled, RIB_GOOGLE_CLIENT_ID/SECRET)",
        status,
        sorted(reasons),
    )
    return GmailError(
        "sending is temporarily unavailable on this server; the operator has been alerted.",
        code="gmail_service_misconfigured",
    )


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
    if reasons & MISCONFIGURED_REASONS:
        raise _misconfigured(status, reasons)
    logger.warning("gmail token refresh failed status=%s reasons=%s", status, sorted(reasons))
    if status in (400, 401) and reasons & {"invalid_grant", "unauthorized_client"}:
        raise GmailError(
            "Google no longer accepts this account's connection; reconnect it.",
            code="gmail_reauth_needed",
        )
    if status >= 500 or status == 429:
        raise GmailError("Google is not answering right now.", code="gmail_unavailable")
    raise GmailError("Google refused the token request.", code="gmail_rejected")


@dataclass(frozen=True, slots=True)
class Sent:
    """Gmail's ids for a sent message; the thread id matches replies (ADR-031)."""

    message_id: str
    thread_id: str | None


def send_raw(token: str, raw: bytes, *, call: HttpCall | None = None) -> str:
    """Send an RFC 5322 message; returns Gmail's message id."""

    return send_raw_full(token, raw, call=call).message_id


def send_raw_full(
    token: str, raw: bytes, *, call: HttpCall | None = None, thread_id: str | None = None
) -> Sent:
    """Send an RFC 5322 message; returns Gmail's message and thread ids."""

    payload_out: dict[str, str] = {"raw": base64.urlsafe_b64encode(raw).decode("ascii")}
    if thread_id:
        payload_out["threadId"] = thread_id  # a follow-up stays in the original thread
    body = json.dumps(payload_out).encode("ascii")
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
        thread = payload.get("threadId")
        return Sent(message_id, thread if isinstance(thread, str) and thread else None)
    reasons = _reasons(payload)
    if reasons & MISCONFIGURED_REASONS:
        raise _misconfigured(status, reasons)
    logger.warning("gmail send failed status=%s reasons=%s", status, sorted(reasons))
    if status in (200, 500):
        raise GmailError(
            "Gmail did not confirm the email; it may have been sent.",
            code="gmail_outcome_unknown",
        )
    if status == 429 or (status == 403 and reasons & RATE_REASONS):
        raise GmailError("Gmail's sending limit was reached; try later.", code="gmail_rate_limited")
    if status == 401 or (status == 403 and "insufficientPermissions" in reasons):
        raise GmailError(
            "Gmail refused this account's permission; reconnect it.", code="gmail_reauth_needed"
        )
    if status in (502, 503, 504):
        raise GmailError("Gmail is not answering right now.", code="gmail_unavailable")
    if status > 500:
        raise GmailError(
            "Gmail did not confirm the email; it may have been sent.",
            code="gmail_outcome_unknown",
        )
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

    return send_full(
        connection, vault, settings, user_id=user_id, account_id=account_id, raw=raw, call=call
    ).message_id


def send_full(
    connection: sqlite3.Connection,
    vault: TokenVault,
    settings: Settings,
    *,
    user_id: int,
    account_id: int,
    raw: bytes,
    call: HttpCall | None = None,
    thread_id: str | None = None,
) -> Sent:
    """As :func:`send`, also returning Gmail's thread id."""

    refresh = email_accounts.refresh_token(
        connection, vault, user_id=user_id, account_id=account_id
    )
    try:
        token = access_token(refresh, settings, call=call)
        return send_raw_full(token, raw, call=call, thread_id=thread_id)
    except GmailError as exc:
        if exc.code == "gmail_reauth_needed":
            email_accounts.mark_needs_reauth(connection, account_id=account_id)
        raise
