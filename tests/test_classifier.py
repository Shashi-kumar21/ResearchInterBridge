"""Phase 11c: the rules-only reply classifier (ADR-031). SYNTHETIC data only."""

from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

from research_inter_bridge import classifier, db, replies, suppression
from research_inter_bridge.classifier import classify
from research_inter_bridge.errors import SendError
from tests.reply_samples import SAMPLES
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_send_worker import queued

PROF = "jane.doe@cs.example.edu"


def evaluate() -> tuple[dict[str, tuple[float, float]], list[tuple[str, str, str]]]:
    """Per-class (precision, recall) over the synthetic set, plus the failures."""

    tp: Counter[str] = Counter()
    fp: Counter[str] = Counter()
    fn: Counter[str] = Counter()
    failures: list[tuple[str, str, str]] = []
    for expected, headers, text, report in SAMPLES:
        got = classify(headers, text, report).cls
        if got == expected:
            tp[expected] += 1
        else:
            fp[got] += 1
            fn[expected] += 1
            failures.append((expected, got, text[:60]))
    classes = {expected for expected, *_ in SAMPLES}
    metrics = {
        cls: (
            tp[cls] / (tp[cls] + fp[cls]) if tp[cls] + fp[cls] else 1.0,
            tp[cls] / (tp[cls] + fn[cls]) if tp[cls] + fn[cls] else 1.0,
        )
        for cls in sorted(classes)
    }
    return metrics, failures


def test_the_synthetic_evaluation(capsys: pytest.CaptureFixture[str]) -> None:
    metrics, failures = evaluate()
    with capsys.disabled():
        print("\nclass            precision  recall")
        for cls, (precision, recall) in metrics.items():
            print(f"{cls:16} {precision:9.2f} {recall:7.2f}")
        for expected, got, text in failures:
            print(f"FAIL expected={expected} got={got}: {text!r}")

    # Effects need certainty: a false stop or rejection would block a real professor.
    assert metrics["stop"][0] == 1.0 and metrics["rejection"][0] == 1.0
    assert metrics["bounce"] == (1.0, 1.0)
    accuracy = 1 - len(failures) / len(SAMPLES)
    assert accuracy >= 0.85, failures


def test_headers_come_first() -> None:
    hard = classify({"from": "mailer-daemon@x"}, "Dear Asha, happy to discuss", "Status: 5.1.1")
    assert (hard.cls, hard.bounce_status, hard.bounce_kind) == ("bounce", "5.1.1", "global")
    ooo = classify({"auto-submitted": "auto-replied"}, "Please do not contact me; I'm away")
    assert ooo.cls == "out_of_office"


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        ("5.1.1", "global"),
        ("5.1.2", "global"),
        ("5.1.3", "global"),
        ("5.1.10", "global"),
        ("5.7.1", "send"),
        ("5.2.2", "send"),
        ("5.4.4", "send"),
        ("4.4.1", "soft"),
        (None, "send"),
    ],
)
def test_bounce_codes(status: str | None, kind: str) -> None:
    report = f"Status: {status}" if status else ""
    result = classify({"from": "postmaster@uni.example.edu"}, "delivery failed", report)
    assert (result.bounce_status, result.bounce_kind) == (status, kind)


def test_quoted_history_and_signatures_are_ignored() -> None:
    # The quoted original mentions "remove me"; the signature mentions "unsubscribe".
    text = "Thank you for your email, I will review it.\n-- \nUnsubscribe from the lab list" + (
        "\n\nOn Mon wrote:\n> please remove me"
    )
    assert classifier.new_text(text) == "Thank you for your email, I will review it."
    assert classify({}, text).cls == "neutral"
    assert classify({}, "> do not contact me\nok").cls == "needs_review"


def test_thresholds_ties_and_stop_precedence() -> None:
    weak_rejection = classify({}, "Unfortunately, best of luck with your search.")
    assert weak_rejection.cls == "needs_review" and weak_rejection.confidence < 0.8
    stop_and_positive = classify({}, "Happy to talk, but please do not contact me on this address.")
    assert stop_and_positive.cls == "stop"
    tie = classify({}, "Transcripts? Are you available?")  # 0.5 documents vs 0.5 meeting
    assert tie.cls == "needs_review"


def test_evidence_is_canonical_phrases_from_the_rule_table() -> None:
    result = classify({}, "Dear Asha, I am VERY interested — happy to discuss!!")
    canonical = {rule.phrase for rule in classifier.RULES}
    assert result.cls == "positive"
    assert set(result.phrases) <= canonical and "VERY" not in " ".join(result.phrases)
    assert len({rule.id for rule in classifier.RULES}) == len(classifier.RULES)
    assert classifier.RULESET_VERSION


def test_out_of_office_never_counts_as_a_reply() -> None:
    assert "out_of_office" in replies.NOT_A_REPLY


# --------------------------------------------------------------------------- #
# effects and Change class
# --------------------------------------------------------------------------- #


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def stored_reply(
    connection: sqlite3.Connection, tmp_path: Path, cls: str, **result: object
) -> tuple[int, int, int]:
    user, _, send = queued(connection, tmp_path, datetime.now(UTC))
    cursor = connection.execute(
        "INSERT INTO email_replies (user_id, send_id, gmail_message_id, class, confidence, "
        "received_at, created_at) "
        "VALUES (?, ?, 'm1', ?, 0.9, 't', 't')",
        (user, send.id, cls),
    )
    reply_id = int(cursor.lastrowid or 0)
    replies.apply_effects(
        connection,
        user_id=user,
        reply_id=reply_id,
        send_id=send.id,
        result=classifier.Classification(
            cls=cls, confidence=float(result.pop("confidence", 0.9)), **result
        ),  # type: ignore[arg-type]
    )
    return user, send.id, reply_id


def test_a_confident_stop_suppresses_for_this_student_with_its_source(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, reply_id = stored_reply(connection, tmp_path, "stop")

    row = connection.execute("SELECT reason, source, reply_id FROM suppressed_addresses").fetchone()
    assert tuple(row) == ("stop", "classifier", reply_id)
    assert connection.execute("SELECT COUNT(*) FROM global_suppressions").fetchone()[0] == 0
    assert suppression.reason_for(connection, user_id=user, address=PROF) == "stop"


def test_a_low_confidence_rejection_has_no_effect(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    stored_reply(connection, tmp_path, "rejection", confidence=0.7)

    assert connection.execute("SELECT COUNT(*) FROM suppressed_addresses").fetchone()[0] == 0


def test_only_5_1_x_bounces_suppress_globally(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    stored_reply(
        connection, tmp_path, "bounce", confidence=1.0, bounce_status="5.2.2", bounce_kind="send"
    )
    assert connection.execute("SELECT COUNT(*) FROM global_suppressions").fetchone()[0] == 0

    connection.execute("DELETE FROM email_replies")
    connection.execute("DELETE FROM email_sends")
    replies.apply_effects(
        connection,
        user_id=1,
        reply_id=0,
        send_id=None,
        result=classifier.Classification(cls="bounce", confidence=1.0, bounce_kind="global"),
    )
    assert (
        connection.execute("SELECT COUNT(*) FROM global_suppressions").fetchone()[0] == 0
    )  # no send, no address


def test_a_global_hard_bounce_suppresses_the_address_for_everyone(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    stored_reply(
        connection,
        tmp_path,
        "bounce",
        confidence=1.0,
        bounce_status="5.1.1",
        bounce_kind="global",
        bounce_recipients=(PROF,),  # the report names this exact recipient
    )

    assert connection.execute("SELECT address, reason FROM global_suppressions").fetchone()[:] == (
        PROF,
        "hard_bounce",
    )


def test_change_class_reverses_exactly_the_classifier_entry(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, reply_id = stored_reply(connection, tmp_path, "stop")
    suppression.add(connection, user_id=user, address="kept@example.org")  # a manual opt-out

    changed = replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="neutral")

    assert changed.cls == "neutral" and changed.reviewed
    assert suppression.reason_for(connection, user_id=user, address=PROF) is None
    assert suppression.reason_for(connection, user_id=user, address="kept@example.org") == "opt_out"

    replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="rejection")
    row = connection.execute(
        "SELECT reason, source FROM suppressed_addresses WHERE address = ?", (PROF,)
    ).fetchone()
    assert tuple(row) == ("rejection", "classifier")


def test_a_manual_opt_out_is_never_overwritten_or_removed(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, send = queued(connection, tmp_path, datetime.now(UTC))
    suppression.add(connection, user_id=user, address=PROF)
    cursor = connection.execute(
        "INSERT INTO email_replies (user_id, send_id, gmail_message_id, class, confidence, "
        "received_at, created_at) "
        "VALUES (?, ?, 'm2', 'stop', 0.9, 't', 't')",
        (user, send.id),
    )
    reply_id = int(cursor.lastrowid or 0)
    replies.apply_effects(
        connection,
        user_id=user,
        reply_id=reply_id,
        send_id=send.id,
        result=classifier.Classification(cls="stop", confidence=0.9),
    )

    replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="positive")

    row = connection.execute("SELECT reason, source FROM suppressed_addresses").fetchone()
    assert tuple(row) == ("opt_out", "manual")


def test_change_class_is_private_and_refuses_bounces(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    user, _, reply_id = stored_reply(
        connection, tmp_path, "bounce", confidence=1.0, bounce_kind="send"
    )

    with pytest.raises(SendError) as excinfo:
        replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="positive")
    assert excinfo.value.code == "reply_is_bounce"
    with pytest.raises(SendError) as excinfo:
        replies.change_class(connection, user_id=user + 99, reply_id=reply_id, new_class="positive")
    assert excinfo.value.code == "reply_missing"
    with pytest.raises(SendError):
        replies.change_class(connection, user_id=user, reply_id=reply_id, new_class="bogus")


def test_a_dead_forward_or_alias_never_blocks_the_professor_for_everyone(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """QA B1 on #77: the report must name the send's recipient to be global."""

    report = (
        "Reporting-MTA: dns; mx.example.edu\n\n"
        "Final-Recipient: rfc822; old.alias@cs.example.edu\nStatus: 5.1.1"
    )
    result = classify({"from": "mailer-daemon@googlemail.com"}, "Address not found.", report)
    assert (
        result.bounce_recipients == ("old.alias@cs.example.edu",) and result.bounce_kind == "global"
    )

    stored_reply(
        connection,
        tmp_path,
        "bounce",
        confidence=1.0,
        bounce_status="5.1.1",
        bounce_kind="global",
        bounce_recipients=result.bounce_recipients,
    )

    assert connection.execute("SELECT COUNT(*) FROM global_suppressions").fetchone()[0] == 0


def test_only_final_recipient_counts_in_a_forward(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """In a forward, Original-Recipient is the professor and Final-Recipient the dead target."""

    report = (
        "Original-Recipient: rfc822;Jane.Doe@CS.example.edu\n"
        "Final-Recipient: rfc822; <old.alias@cs.example.edu>\nAction: failed\nStatus: 5.1.1"
    )
    result = classify({"from": "postmaster@x"}, "", report)
    assert result.bounce_recipients == ("old.alias@cs.example.edu",)

    stored_reply(
        connection,
        tmp_path,
        "bounce",
        confidence=1.0,
        bounce_status="5.1.1",
        bounce_kind="global",
        bounce_recipients=result.bounce_recipients,
    )

    assert connection.execute("SELECT COUNT(*) FROM global_suppressions").fetchone()[0] == 0


def test_away_leans_to_out_of_office() -> None:
    assert classify({}, "I'm away this week and will reply on return.").cls == "out_of_office"
