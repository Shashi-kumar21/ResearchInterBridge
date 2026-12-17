"""Classified replies (Phase 11, ADR-031): storage and export.

A reply row holds ids, the class, the confidence, the rule ids and the
canonical phrases from our rule table. Never a body, an attachment or other
recipients' addresses. Rows cascade with the account, and the worker deletes
them 12 months after the send (11b).
"""

from __future__ import annotations

import json
import sqlite3

CLASSES = (
    "positive",
    "meeting",
    "documents",
    "neutral",
    "rejection",
    "out_of_office",
    "bounce",
    "stop",
    "needs_review",
)


def export_payload(connection: sqlite3.Connection, user_id: int) -> list[dict[str, object]]:
    """Class, confidence, rules and phrases per reply: no message content."""

    return [
        {
            "send_id": None if row["send_id"] is None else int(row["send_id"]),
            "class": str(row["class"]),
            "confidence": float(row["confidence"]),
            "rules": json.loads(row["rules_json"]),
            "evidence": json.loads(row["evidence_json"]),
            "received_at": str(row["received_at"]),
            "reviewed": bool(row["reviewed"]),
        }
        for row in connection.execute(
            "SELECT * FROM email_replies WHERE user_id = ? ORDER BY received_at, id", (user_id,)
        )
    ]
