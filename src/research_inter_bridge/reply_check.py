"""The 15-minute reply check (Phase 11b, ADR-031).

Per opted-in account, at most once every :data:`CHECK_EVERY`:

1. Get a fresh access token, in memory only (as in 10c).
2. **First run:** read the account's current ``historyId`` and stop. Earlier
   mail is never read.
3. **Later runs:** one ``users.history.list`` from the stored cursor, filtered
   to ``messageAdded``. Only messages whose ``threadId`` belongs to one of
   **our** sends are fetched in full; every other message is skipped by id.
4. **Bounces outside our threads:** one
   ``messages.list?q=from:mailer-daemon newer_than:2d``, read as **metadata
   only** (``References``, ``In-Reply-To``, ``Content-Type``). Only a report
   that references one of our Message-IDs is fetched in full.
5. Each matched message is handed to :func:`classify_message`. That is a
   placeholder until 11c and records ``needs_review`` with no effect. The
   Gmail message id is unique, so each message is processed once.
6. Store the new cursor.

Errors:

* An expired cursor (HTTP 404) restarts from the current ``historyId`` and
  re-reads nothing.
* ``403 insufficientPermissions`` turns reply tracking off with an audited
  notice, and never marks the account as needing reconnection (QA n3 on #75).
* A token refused by Google uses the 10c reauth path.

Logs carry ids and status codes only, never addresses or text.
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from . import classifier, db, email_accounts, gmail_send, notifications, replies
from .config import Settings
from .logging import get_logger

logger = get_logger(__name__)

API = "https://gmail.googleapis.com/gmail/v1/users/me"
CHECK_EVERY = timedelta(minutes=15)
HTTP_TIMEOUT_SECONDS = 15.0
MAX_HISTORY_PAGES = 5
RETENTION = timedelta(days=365)
METADATA_HEADERS = ("References", "In-Reply-To", "Content-Type", "Auto-Submitted")
#: Sent messages whose real Message-ID is read back per check (metadata only).
MAX_ID_LOOKUPS = 25
DAEMON_QUERY = "from:(mailer-daemon OR postmaster) newer_than:2d"
#: Incomplete checks in a row before moving on (coverage then restarts).
MAX_FAIL_STREAK = 8
_MESSAGE_ID = re.compile(r"<[^<>\s]+@[^<>\s]+>")

#: ``get(url, headers, timeout) -> (status, json_body)``; injectable for tests.
HttpGet = Callable[[str, Mapping[str, str], float], tuple[int, dict[str, object]]]


def http_get(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int, dict[str, object]]:
    """A GET over TLS with a timeout. Bodies and headers are never logged."""

    request = urllib.request.Request(url, method="GET", headers=dict(headers))  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return int(response.status), _json(response.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), _json(exc.read())
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        return 0, {}


def _json(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True, slots=True)
class Message:
    """A fetched message, in memory only. Nothing here is stored as is."""

    id: str
    thread_id: str
    headers: dict[str, str]
    text: str
    content_type: str = ""
    report: str = ""  # the delivery-status part of a bounce, if any


@dataclass(slots=True)
class CheckResult:
    status: str  # 'ok', 'started', 'restarted', 'tracking_lost', 'error'
    processed: int = 0
    fetched_full: int = 0
    skipped: int = 0
    calls: list[str] = field(default_factory=list)


def classify_message(message: Message) -> classifier.Classification:
    """Classify a fetched message with the rule table (11c)."""

    return classifier.classify(message.headers, message.text, message.report)


def _headers(payload: Mapping[str, object]) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in payload.get("headers") or []:  # type: ignore[union-attr]
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            found[str(item["name"]).lower()] = str(item.get("value", ""))
    return found


def _decode(data: object) -> str:
    if not isinstance(data, str):
        return ""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode(
            "utf-8", errors="replace"
        )
    except ValueError:
        return ""


def parse_message(raw: Mapping[str, object]) -> Message:
    """Plain-text body and a delivery-status part, from a ``format=full`` response."""

    payload = raw.get("payload") or {}
    assert isinstance(payload, dict)
    texts: list[str] = []
    report: list[str] = []

    def walk(part: Mapping[str, object]) -> None:
        mime = str(part.get("mimeType", "")).lower()
        body = part.get("body") or {}
        data = body.get("data") if isinstance(body, dict) else None
        if mime == "text/plain":
            texts.append(_decode(data))
        elif mime == "message/delivery-status":
            report.append(_decode(data))
        for child in part.get("parts") or []:  # type: ignore[union-attr]
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    headers = _headers(payload)
    return Message(
        id=str(raw.get("id", "")),
        thread_id=str(raw.get("threadId", "")),
        headers=headers,
        text="\n".join(texts),
        content_type=headers.get("content-type", ""),
        report="\n".join(report),
    )


def _referenced_ids(headers: Mapping[str, str]) -> set[str]:
    joined = f"{headers.get('references', '')} {headers.get('in-reply-to', '')}"
    return set(_MESSAGE_ID.findall(joined))


class _Gmail:
    """Authorised GETs for one account; records each URL path (no query values)."""

    def __init__(self, token: str, get: HttpGet, result: CheckResult) -> None:
        self._token = token
        self._get = get
        self._result = result

    def __call__(self, path: str, params: Mapping[str, object] | None = None) -> tuple[int, dict]:
        query = urllib.parse.urlencode(params or {}, doseq=True)
        self._result.calls.append(path)
        return self._get(
            f"{API}/{path}{'?' + query if query else ''}",
            {"Authorization": f"Bearer {self._token}"},
            HTTP_TIMEOUT_SECONDS,
        )


def _insufficient(payload: Mapping[str, object]) -> bool:
    return "insufficientPermissions" in json.dumps(payload.get("error", ""))


def _our_threads(
    connection: sqlite3.Connection, user_id: int, account_id: int, thread_ids: Sequence[str]
) -> dict[str, list[sqlite3.Row]]:
    if not thread_ids:
        return {}
    placeholders = ", ".join("?" for _ in thread_ids)
    rows = connection.execute(
        f"SELECT id, gmail_thread_id, gmail_message_id, message_id, rfc_message_id "  # noqa: S608
        f"FROM email_sends "
        f"WHERE user_id = ? AND sender_account_id = ? AND gmail_thread_id IN ({placeholders})",
        (user_id, account_id, *thread_ids),
    ).fetchall()
    found: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        found.setdefault(str(row["gmail_thread_id"]), []).append(row)
    return found


def _sends_by_message_id(
    connection: sqlite3.Connection, user_id: int, message_ids: set[str]
) -> sqlite3.Row | None:
    if not message_ids:
        return None
    placeholders = ", ".join("?" for _ in message_ids)
    row: sqlite3.Row | None = connection.execute(
        f"SELECT id, gmail_thread_id, gmail_message_id, message_id, rfc_message_id "  # noqa: S608
        f"FROM email_sends WHERE user_id = ? AND (message_id IN ({placeholders}) "
        f"OR rfc_message_id IN ({placeholders})) LIMIT 1",
        (user_id, *message_ids, *message_ids),
    ).fetchone()
    return row


def _our_ids(send: sqlite3.Row) -> set[str]:
    """Both the client Message-ID and the one Gmail actually sent (QA B1 on #76)."""

    return {str(v) for v in (send["message_id"], send["rfc_message_id"]) if v}


def _seen(connection: sqlite3.Connection, message_id: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM email_replies WHERE gmail_message_id = ?", (message_id,)
        ).fetchone()
        is not None
    )


def _record(
    connection: sqlite3.Connection,
    *,
    user_id: int,
    account_id: int,
    send_id: int,
    message: Message,
    now: datetime,
) -> tuple[int, classifier.Classification] | None:
    """Insert the classified reply (inside the caller's transaction)."""

    result = classify_message(message)
    cursor = connection.execute(
        "INSERT INTO email_replies (user_id, send_id, account_id, gmail_message_id, "
        "gmail_thread_id, class, original_class, confidence, rules_json, evidence_json, "
        "bounce_status, received_at, created_at, return_date, rfc_message_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (gmail_message_id) DO NOTHING",
        (
            user_id,
            send_id,
            account_id,
            message.id,
            message.thread_id,
            result.cls,
            result.cls,
            result.confidence,
            json.dumps(list(result.rules)),
            json.dumps(list(result.phrases)),
            result.bounce_status,
            now.isoformat(),
            now.isoformat(),
            _return_iso(result.return_date, now),
            next(iter(_MESSAGE_ID.findall(message.headers.get("message-id", ""))), None),
        ),
    )
    if not cursor.rowcount:
        return None
    reply_id = int(cursor.lastrowid or 0)
    notifications.for_reply(
        connection,
        user_id=user_id,
        reply_id=reply_id,
        send_id=send_id,
        cls=result.cls,
        bounce_status=result.bounce_status,
    )
    return reply_id, result


def _return_iso(value: tuple[int, ...] | None, received: datetime) -> str | None:
    """A stated return date as ISO; a day and month without a year is the next one."""

    if not value:
        return None
    try:
        if len(value) == 3:
            candidate = date(value[0], value[1], value[2])
        else:
            candidate = date(received.year, value[0], value[1])
            if candidate < received.date():
                candidate = date(received.year + 1, value[0], value[1])
    except (ValueError, OverflowError):
        return None
    # Ignore absurd dates ("back on 9999-12-31"; QA B4 on #78).
    if not received.date() <= candidate <= (received + timedelta(days=180)).date():
        return None
    return candidate.isoformat()


def check_account(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    user_id: int,
    account_id: int,
    now: datetime | None = None,
    get: HttpGet | None = None,
    call: gmail_send.HttpCall | None = None,
) -> CheckResult:
    moment = now or datetime.now(UTC)
    result = CheckResult(status="ok")
    row = connection.execute(
        "SELECT history_id FROM connected_email_accounts WHERE id = ? AND user_id = ? "
        "AND reply_tracking = 1",
        (account_id, user_id),
    ).fetchone()
    if row is None:
        return CheckResult(status="tracking_off")
    vault = email_accounts.vault_from_settings(settings)
    refresh = email_accounts.refresh_token(
        connection, vault, user_id=user_id, account_id=account_id
    )

    def stamp(history_id: object | None, *, ok: bool = False, fresh: bool = False) -> None:
        """Record the check. ``ok``: history was read fully. ``fresh``: a new cursor
        started, so nothing before now is covered."""

        with db.transaction(connection):
            connection.execute(
                "UPDATE connected_email_accounts SET reply_checked_at = ?, "
                "history_id = COALESCE(?, history_id), "
                "reply_ok_at = CASE WHEN ? THEN ? ELSE reply_ok_at END, "
                "tracking_since = CASE WHEN ? THEN ? ELSE tracking_since END WHERE id = ?",
                (
                    moment.isoformat(),
                    None if history_id is None else str(history_id),
                    ok,
                    moment.isoformat(),
                    fresh,
                    moment.isoformat(),
                    account_id,
                ),
            )

    try:
        token = gmail_send.access_token(refresh, settings, call=call)
    except gmail_send.GmailError as exc:
        if exc.code == "gmail_reauth_needed":
            email_accounts.mark_needs_reauth(connection, account_id=account_id)
        logger.warning("reply check token failed account=%s code=%s", account_id, exc.code)
        stamp(None)  # wait the full interval before trying again
        return CheckResult(status="error")
    gmail = _Gmail(token, get or http_get, result)

    def lose_tracking() -> CheckResult:
        email_accounts.set_reply_tracking(
            connection, user_id=user_id, account_id=account_id, enabled=False
        )
        with db.transaction(connection):
            audit_id = db.record_audit_event(
                connection,
                actor="system",
                action="email_account.reply_tracking_lost",
                outcome="success",
                target_type="email_account",
                target_id=str(account_id),
                metadata={"reason": "insufficient_permissions"},
            )
            notifications.add(
                connection,
                user_id=user_id,
                kind="reply_tracking_lost",
                target_type="email_account",
                target_id=account_id,
                event_key=f"account:{account_id}:{audit_id}",
            )
        logger.warning("reply tracking lost account=%s (read permission missing)", account_id)
        return CheckResult(status="tracking_lost", calls=result.calls)

    def restart() -> str | None:
        status, profile = gmail("profile")
        if status == 403 and _insufficient(profile):
            return None
        return str(profile.get("historyId")) if status == 200 and profile.get("historyId") else ""

    if row["history_id"] is None:
        fresh = restart()
        if fresh is None:
            return lose_tracking()
        stamp(fresh or None, ok=bool(fresh), fresh=bool(fresh))
        result.status = "started"
        return result

    incomplete = False
    # Read back the Message-ID Gmail actually sent, once per sent message
    # (metadata only), so matching survives a rewritten client ID (QA B1 on #76).
    for pending in connection.execute(
        "SELECT id, gmail_message_id FROM email_sends WHERE user_id = ? AND sender_account_id = ? "
        "AND gmail_message_id IS NOT NULL AND rfc_message_id IS NULL ORDER BY id DESC LIMIT ?",
        (user_id, account_id, MAX_ID_LOOKUPS),
    ).fetchall():
        status, meta = gmail(
            f"messages/{pending['gmail_message_id']}",
            {"format": "metadata", "metadataHeaders": ["Message-ID"]},
        )
        if status == 404:
            # The sent copy was deleted: store an empty sentinel so it is not
            # looked up on every check (QA nit on #76).
            with db.transaction(connection):
                connection.execute(
                    "UPDATE email_sends SET rfc_message_id = '' WHERE id = ?", (int(pending["id"]),)
                )
            continue
        if status != 200:
            incomplete = True  # retried next check (QA R1b on #78)
            continue
        found = _MESSAGE_ID.findall(_headers(meta.get("payload") or {}).get("message-id", ""))
        if found:
            with db.transaction(connection):
                connection.execute(
                    "UPDATE email_sends SET rfc_message_id = ? WHERE id = ?",
                    (found[0], int(pending["id"])),
                )

    added: list[tuple[str, str]] = []
    last_entry: object | None = None
    cursor = str(row["history_id"])
    latest: object | None = None
    page_token: str | None = None
    for _ in range(MAX_HISTORY_PAGES):
        params: dict[str, object] = {"startHistoryId": cursor, "historyTypes": "messageAdded"}
        if page_token:
            params["pageToken"] = page_token
        status, payload = gmail("history", params)
        if status == 404:
            fresh = restart()
            if fresh is None:
                return lose_tracking()
            # Earlier history is gone: coverage starts again from now.
            stamp(fresh or None, ok=bool(fresh), fresh=bool(fresh))
            result.status = "restarted"
            return result
        if status == 403 and _insufficient(payload):
            return lose_tracking()
        if status != 200:
            logger.warning("reply check history failed account=%s status=%s", account_id, status)
            stamp(None)
            result.status = "error"
            return result
        latest = payload.get("historyId", latest)
        for entry in payload.get("history") or []:  # type: ignore[union-attr]
            if isinstance(entry, dict) and entry.get("id"):
                last_entry = entry["id"]
            for added_item in (entry or {}).get("messagesAdded") or []:
                message = (added_item or {}).get("message") or {}
                if "SENT" in (message.get("labelIds") or []):
                    continue  # our own outgoing mail
                if message.get("id") and message.get("threadId"):
                    added.append((str(message["id"]), str(message["threadId"])))
        page_token = payload.get("nextPageToken")  # type: ignore[assignment]
        if not page_token:
            break
    if page_token:
        # More history than one check reads: advance only as far as we read.
        latest = last_entry

    threads = _our_threads(connection, user_id, account_id, sorted({t for _, t in added}))
    for message_id, thread_id in added:
        sends = threads.get(thread_id)
        if not sends or _seen(connection, message_id):
            result.skipped += 1
            continue
        status, raw = gmail(f"messages/{message_id}", {"format": "full"})
        if status == 404:
            continue  # deleted since: nothing to read
        if status != 200:
            incomplete = True  # transient: read it again next time (QA R1 on #78)
            continue
        result.fetched_full += 1
        message = parse_message(raw)
        ours = set().union(*(_our_ids(s) for s in sends))
        refs = _referenced_ids(message.headers)
        send = next((s for s in sends if _our_ids(s) & refs), sends[0])
        if refs and not refs & ours and not message.report:
            if any(s["rfc_message_id"] is None for s in sends):
                # Our real Message-ID is not known yet (read-back failed, not
                # reached, or missing), so this may still be a reply: read it
                # again next time rather than skip it (QA R1b on #78).
                incomplete = True
                continue
            result.skipped += 1
            continue  # same thread, but not a reply to one of our messages
        with db.transaction(connection):
            stored = _record(
                connection,
                user_id=user_id,
                account_id=account_id,
                send_id=int(send["id"]),
                message=message,
                now=moment,
            )
            if stored is not None:
                # Same transaction: the reply and its effects commit together.
                replies.apply_effects(
                    connection,
                    user_id=user_id,
                    reply_id=stored[0],
                    send_id=int(send["id"]),
                    result=stored[1],
                    own_transaction=False,
                )
        result.processed += 1

    # Delivery reports that Gmail did not thread with our message: metadata only.
    status, listing = gmail("messages", {"q": DAEMON_QUERY})
    if status != 200:
        incomplete = True  # a bounce may have been missed
    if status == 200:
        for item in listing.get("messages") or []:  # type: ignore[union-attr]
            report_id = str((item or {}).get("id", ""))
            if not report_id or _seen(connection, report_id):
                continue
            status, meta = gmail(
                f"messages/{report_id}",
                {"format": "metadata", "metadataHeaders": list(METADATA_HEADERS)},
            )
            if status != 200:
                incomplete = incomplete or status != 404
                continue
            send = _sends_by_message_id(
                connection, user_id, _referenced_ids(_headers(meta.get("payload") or {}))
            )
            if send is None:
                result.skipped += 1
                continue
            status, raw = gmail(f"messages/{report_id}", {"format": "full"})
            if status != 200:
                incomplete = incomplete or status != 404
                continue
            result.fetched_full += 1
            with db.transaction(connection):
                stored = _record(
                    connection,
                    user_id=user_id,
                    account_id=account_id,
                    send_id=int(send["id"]),
                    message=parse_message(raw),
                    now=moment,
                )
                if stored is not None:
                    replies.apply_effects(
                        connection,
                        user_id=user_id,
                        reply_id=stored[0],
                        send_id=int(send["id"]),
                        result=stored[1],
                        own_transaction=False,
                    )
            result.processed += 1
    if incomplete:
        # Keep the cursor so the same history is read again (already stored
        # messages are skipped). After MAX_FAIL_STREAK incomplete checks in a row,
        # move on but restart coverage, so no follow-up relies on the gap.
        streak = (
            int(
                connection.execute(
                    "SELECT reply_fail_streak FROM connected_email_accounts WHERE id = ?",
                    (account_id,),
                ).fetchone()[0]
            )
            + 1
        )
        give_up = streak >= MAX_FAIL_STREAK
        stamp(latest if give_up else None, ok=False, fresh=give_up)
        with db.transaction(connection):
            connection.execute(
                "UPDATE connected_email_accounts SET reply_fail_streak = ? WHERE id = ?",
                (0 if give_up else streak, account_id),
            )
        if give_up:
            logger.warning(
                "reply check gave up on a message account=%s; coverage restarted", account_id
            )
        result.status = "incomplete"
        return result
    with db.transaction(connection):
        connection.execute(
            "UPDATE connected_email_accounts SET reply_fail_streak = 0 WHERE id = ?", (account_id,)
        )
    # A cut-off history read did not see everything, so it is not a full check.
    stamp(latest, ok=not page_token)
    return result


def due_accounts(connection: sqlite3.Connection, *, now: datetime) -> list[tuple[int, int]]:
    """Accounts with tracking on whose last check is older than :data:`CHECK_EVERY`."""

    return [
        (int(row[0]), int(row[1]))
        for row in connection.execute(
            "SELECT user_id, id FROM connected_email_accounts WHERE reply_tracking = 1 "
            "AND needs_reauth = 0 AND (reply_checked_at IS NULL OR reply_checked_at <= ?)",
            ((now - CHECK_EVERY).isoformat(),),
        )
    ]


def sweep(connection: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Delete reply rows older than 12 months (QA n2 on #74)."""

    cutoff = ((now or datetime.now(UTC)) - RETENTION).isoformat()
    with db.transaction(connection):
        cursor = connection.execute("DELETE FROM email_replies WHERE received_at < ?", (cutoff,))
    return int(cursor.rowcount)


def run_due(
    connection: sqlite3.Connection,
    settings: Settings,
    *,
    now: datetime | None = None,
    get: HttpGet | None = None,
    call: gmail_send.HttpCall | None = None,
) -> int:
    """Check every due account once; returns how many were checked."""

    moment = now or datetime.now(UTC)
    checked = 0
    for user_id, account_id in due_accounts(connection, now=moment):
        try:
            check_account(
                connection,
                settings,
                user_id=user_id,
                account_id=account_id,
                now=moment,
                get=get,
                call=call,
            )
        except Exception:  # noqa: BLE001 - one account must not stop the others
            logger.exception("reply check failed account=%s", account_id)
        checked += 1
    return checked
