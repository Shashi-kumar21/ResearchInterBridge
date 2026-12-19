"""Phase 10g: claim-time guardrails, caps by claim day, pause and resume (ADR-029)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from research_inter_bridge import db, drafts, email_accounts, send_worker, sendpolicy, sends
from research_inter_bridge.errors import SendError
from tests.test_api_drafts import _no_network  # noqa: F401 - autouse fixture
from tests.test_gmail_send import FakeGoogle
from tests.test_send_worker import LATER, VAULT, api, queued, run, status_of  # noqa: F401

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture
def connection(tmp_path: Path):
    with db.session(tmp_path / "app.db") as conn:
        db.apply_migrations(conn)
        yield conn


def history(
    connection: sqlite3.Connection,
    row: sends.Send,
    *,
    user: int,
    claimed: list[datetime],
    university: str | None = None,
    account: int | None = None,
    offset: int = 0,
) -> None:
    """Earlier sends from the same student (and account), already claimed."""

    for index, moment in enumerate(claimed):
        connection.execute(
            "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
            "VALUES (?, 'faculty', ?, 'x', 'x')",
            (user, 5000 + offset + index),
        )
        draft_id = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
        stamp = sendpolicy.iso(moment)
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, "
            "sender_account_id, message_id, status, send_after, attempts, created_at, "
            "updated_at, university_key, claimed_at) "
            "VALUES (?, ?, 1, ?, ?, ?, 'sent', ?, 1, ?, ?, ?, ?)",
            (
                user,
                draft_id,
                f"h{offset + index}",
                account if account is not None else row.sender_account_id,
                f"<h{offset + index}@gmail.com>",
                stamp,
                stamp,
                stamp,
                university,
                stamp,
            ),
        )


def university_of(connection: sqlite3.Connection, send_id: int) -> str:
    return str(
        connection.execute(
            "SELECT university_key FROM email_sends WHERE id = ?", (send_id,)
        ).fetchone()[0]
    )


# --------------------------------------------------------------------------- #
# pure policy
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("days", "cap", "ceiling"),
    [
        (0, 20, 5),
        (1, 20, 7),
        (3, 20, 12),
        (5, 20, 17),
        (6, 20, 20),
        (30, 20, 20),
        (0, 50, 5),
        (6, 50, 50),
        (0, 3, 3),
    ],
)
def test_warmup_ramps_to_the_plan_cap_over_seven_sending_days(
    days: int, cap: int, ceiling: int
) -> None:
    assert sendpolicy.warmup_ceiling(days, cap) == ceiling


def test_jitter_is_deterministic_and_bounded() -> None:
    values = {
        sendpolicy.jitter_seconds(7, date(2026, 12, 1) + timedelta(days=d)) for d in range(40)
    }

    assert sendpolicy.jitter_seconds(7, date(2026, 12, 1)) == sendpolicy.jitter_seconds(
        7, date(2026, 12, 1)
    )
    assert values <= set(range(31)) and len(values) > 5


def test_local_days_and_mornings_follow_dst() -> None:
    # 2027-03-28 02:00 Berlin: clocks go forward (CET -> CEST).
    before = datetime(2027, 3, 27, 20, 0, tzinfo=UTC)
    morning = sendpolicy.next_local_morning(before, BERLIN)
    start, end = sendpolicy.local_day_bounds(datetime(2027, 3, 28, 12, 0, tzinfo=UTC), BERLIN)

    assert morning == datetime(2027, 3, 28, 7, 0, tzinfo=UTC)  # 09:00 CEST
    assert (end - start) == timedelta(hours=23)


def test_university_names_are_normalised() -> None:
    assert (
        sendpolicy.normalise_university("  Technische   Universität München ")
        == "technische universität münchen"
    )
    assert sendpolicy.normalise_university("  ") is None


# --------------------------------------------------------------------------- #
# migration 24
# --------------------------------------------------------------------------- #


def test_migration_24_rebuilds_the_table_keeping_rows_and_indexes(tmp_path: Path) -> None:
    with db.session(tmp_path / "m.db") as connection:
        db.apply_migrations(connection, db.MIGRATIONS[:23])
        from research_inter_bridge.auth import register

        user = register(
            connection,
            email="asha@example.edu",
            password="correct horse battery staple",
            consents=("personal_data", "document_processing"),
        ).user_id
        connection.execute(
            "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
            "VALUES (?, 'faculty', 1, 'x', 'x')",
            (user,),
        )
        connection.execute(
            "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, message_id, "
            "status, send_after, created_at, updated_at) "
            "VALUES (?, 1, 1, 'h', '<a@x>', 'sent', 's', 'c', 'u')",
            (user,),
        )

        db.apply_migrations(connection)

        row = connection.execute("SELECT * FROM email_sends").fetchone()
        assert (row["status"], row["message_id"], row["university_key"], row["claimed_at"]) == (
            "sent",
            "<a@x>",
            None,
            None,
        )
        names = {
            r[0]
            for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'email_sends'"
            )
        }
        assert {
            "idx_email_sends_live",
            "idx_email_sends_due",
            "idx_email_sends_sending",
            "idx_email_sends_account_claimed",
            "idx_email_sends_university",
            "idx_email_sends_user_send_after",
        } <= names
        # 'paused' is in the live index: the same content cannot be paused twice.
        for message in ("<p1@x>", "<p2@x>"):
            insert = (
                "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, "
                "message_id, status, send_after, created_at, updated_at) "
                "VALUES (?, 1, 2, 'p', ?, 'paused', 's', 'c', 'u')"
            )
            if message == "<p1@x>":
                connection.execute(insert, (user, message))
            else:
                with pytest.raises(sqlite3.IntegrityError):
                    connection.execute(insert, (user, message))


# --------------------------------------------------------------------------- #
# claim-time guardrails
# --------------------------------------------------------------------------- #


def test_spacing_holds_without_costing_an_attempt(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    user, _, send = queued(connection, tmp_path, now)
    claim_at = now + LATER
    history(connection, send, user=user, claimed=[claim_at - timedelta(seconds=30)])

    assert send_worker.claim(connection, send.id, now=claim_at) is None

    row = connection.execute("SELECT * FROM email_sends WHERE id = ?", (send.id,)).fetchone()
    spacing = sendpolicy.spacing_for(int(row["sender_account_id"]), claim_at.date())
    assert (row["status"], row["hold_reason"], row["attempts"]) == ("queued", "spacing", 0)
    assert datetime.fromisoformat(row["send_after"]) == claim_at - timedelta(seconds=30) + spacing
    assert datetime.fromisoformat(row["send_after"]) > claim_at  # never spins

    later = datetime.fromisoformat(row["send_after"])
    assert send_worker.claim(connection, send.id, now=later) is not None


def test_a_new_account_is_held_at_its_warmup_ceiling(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    user, _, send = queued(connection, tmp_path, now)
    claim_at = now + LATER
    earlier = [claim_at - timedelta(minutes=10 * (i + 1)) for i in range(5)]
    history(connection, send, user=user, claimed=earlier)

    assert send_worker.claim(connection, send.id, now=claim_at) is None

    row = connection.execute("SELECT * FROM email_sends WHERE id = ?", (send.id,)).fetchone()
    assert row["hold_reason"] == "account_ceiling"
    assert datetime.fromisoformat(row["send_after"]) == min(earlier) + timedelta(
        hours=24, seconds=1
    )


def test_the_university_cap_holds_until_the_next_local_morning_and_counts_on_the_claim_day(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(send_worker, "university_zone", lambda connection, row: BERLIN)
    start = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)  # 16:00 Berlin
    user, _, send = queued(connection, tmp_path, start)
    university = university_of(connection, send.id)
    assert university == "example university"
    # Five sends to the same university earlier today, from the student's other account.
    other = email_accounts.save_account(
        connection,
        VAULT,
        user_id=user,
        google_sub="sub-2",
        email="asha.lab@gmail.com",
        display_name="Asha Rao",
        refresh_token="1//r2",
        scopes=("https://www.googleapis.com/auth/gmail.send",),
    )
    claimed = [start - timedelta(hours=h) for h in (1, 2, 3, 4, 5)]
    history(
        connection, send, user=user, claimed=claimed[:3], university=university, account=other.id
    )
    history(
        connection,
        send,
        user=user,
        claimed=claimed[3:],
        university=university,
        account=other.id,
        offset=10,
    )
    claim_at = start + LATER

    assert send_worker.claim(connection, send.id, now=claim_at) is None

    row = connection.execute("SELECT * FROM email_sends WHERE id = ?", (send.id,)).fetchone()
    held = datetime.fromisoformat(row["send_after"])
    assert row["hold_reason"] == "university_cap" and row["attempts"] == 0
    assert held == datetime(2026, 12, 2, 8, 0, tzinfo=UTC)  # 09:00 Berlin next day

    # Across midnight the count starts again; the held send counts once, on its claim day.
    assert send_worker.claim(connection, send.id, now=held) is not None
    planned_day_counts = sends.allowance(connection, user_id=user, now=held)
    assert planned_day_counts.day_left == 20 - 1


def test_the_worker_releases_held_sends_without_spinning(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    user, _, send = queued(connection, tmp_path, now)
    history(connection, send, user=user, claimed=[now + LATER - timedelta(seconds=10)])
    google = FakeGoogle()

    assert run(connection, tmp_path, now + LATER, google) == 0
    assert run(connection, tmp_path, now + LATER + timedelta(seconds=1), google) == 0  # still held
    assert google.calls == []
    assert run(connection, tmp_path, now + LATER + timedelta(minutes=3), google) == 1
    assert status_of(connection, send.id) == ("sent", None, 1)


# --------------------------------------------------------------------------- #
# pause and resume
# --------------------------------------------------------------------------- #


def test_a_reconnect_failure_pauses_every_queued_send_of_the_account_and_resume_requeues(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    user, draft_id, send = queued(connection, tmp_path, now)
    # A second queued send from the same account, due later.
    connection.execute(
        "INSERT INTO email_drafts (user_id, target_type, target_id, created_at, updated_at) "
        "VALUES (?, 'faculty', 999, 'x', 'x')",
        (user,),
    )
    other_draft = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
    connection.execute(
        "INSERT INTO email_sends (user_id, draft_id, version_no, content_sha256, "
        "sender_account_id, message_id, status, send_after, created_at, updated_at) "
        "VALUES (?, ?, 1, 'x', ?, '<o@gmail.com>', 'queued', ?, ?, ?)",
        (
            user,
            other_draft,
            send.sender_account_id,
            *(sendpolicy.iso(now + timedelta(hours=1)),) * 3,
        ),
    )

    run(connection, tmp_path, now + LATER, FakeGoogle(token=(400, {"error": "invalid_grant"})))

    statuses = [r[0] for r in connection.execute("SELECT status FROM email_sends ORDER BY id")]
    assert statuses == ["paused", "paused"]

    with pytest.raises(SendError) as excinfo:
        sends.queue(connection, user_id=user, draft_id=draft_id, now=now)  # still live while paused
    assert excinfo.value.code == "send_reauth_needed"

    resumed = sends.resume(
        connection, user_id=user, send_id=send.id, now=now + timedelta(minutes=5)
    )
    assert resumed.status == "queued" and resumed.attempts == 0
    assert datetime.fromisoformat(resumed.send_after) == now + timedelta(minutes=6)
    with pytest.raises(SendError) as excinfo:
        sends.resume(connection, user_id=user, send_id=send.id)
    assert excinfo.value.code == "send_not_paused"


def test_a_paused_send_can_be_cancelled(connection: sqlite3.Connection, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    user, draft_id, send = queued(connection, tmp_path, now)
    account_id = drafts.get_draft(
        connection, user_id=user, draft_id=draft_id
    ).current.sender_account_id
    assert account_id is not None
    run(connection, tmp_path, now + LATER, FakeGoogle(token=(400, {"error": "invalid_grant"})))

    cancelled = sends.cancel(connection, user_id=user, send_id=send.id)

    assert (cancelled.status, cancelled.error_code) == ("cancelled", "undone")


def test_an_operator_misconfiguration_pauses_only_the_send(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    _, _, send = queued(connection, tmp_path, now)

    run(connection, tmp_path, now + LATER, FakeGoogle(token=(401, {"error": "invalid_client"})))

    assert status_of(connection, send.id)[:2] == ("paused", "gmail_service_misconfigured")


def test_resume_route_is_user_scoped(api: tuple[TestClient, int]) -> None:  # noqa: F811
    client, draft_id = api
    send_id = client.post(f"/api/drafts/{draft_id}/send", json={}).json()["id"]

    not_paused = client.post(f"/api/sends/{send_id}/resume")
    assert not_paused.status_code == 409 and not_paused.json()["error"]["code"] == "send_not_paused"
    assert client.post("/api/sends/999/resume").status_code == 404
    listing = client.get(f"/api/drafts/{draft_id}/sends").json()
    assert listing["sends"][0]["hold_reason"] is None


def test_the_plan_cap_is_enforced_again_at_claim(
    connection: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QA n1 on #67: a hold can never push a send into a day that is already full."""

    monkeypatch.setattr(send_worker, "DEFAULT_PLAN_CAP", 2)
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    user, _, send = queued(connection, tmp_path, now)
    other = email_accounts.save_account(
        connection,
        VAULT,
        user_id=user,
        google_sub="sub-3",
        email="asha.x@gmail.com",
        display_name="Asha Rao",
        refresh_token="1//r3",
        scopes=("https://www.googleapis.com/auth/gmail.send",),
    )
    history(
        connection,
        send,
        user=user,
        claimed=[now - timedelta(hours=1), now - timedelta(hours=2)],
        account=other.id,
    )

    assert send_worker.claim(connection, send.id, now=now + LATER) is None

    row = connection.execute("SELECT * FROM email_sends WHERE id = ?", (send.id,)).fetchone()
    assert row["hold_reason"] == "plan_daily_cap"
    # Released at the professor's next working-hours slot: 09:00 Berlin (QA nit on #67).
    assert datetime.fromisoformat(row["send_after"]) == datetime(2026, 12, 2, 8, 0, tzinfo=UTC)


def test_e1_after_a_demotion_queued_sends_are_held_at_the_free_cap(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    """QA e1 on #81: sends queued on 'established' obey the free cap once demoted."""

    from research_inter_bridge.config import Settings

    config = Settings(database_path=tmp_path / "app.db", data_directory=tmp_path / "d")  # type: ignore[call-arg]
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    user, _, send = queued(connection, tmp_path, now)
    other = email_accounts.save_account(
        connection,
        VAULT,
        user_id=user,
        google_sub="sub-3",
        email="asha.x@gmail.com",
        display_name="Asha Rao",
        refresh_token="1//r3",
        scopes=("https://www.googleapis.com/auth/gmail.send",),
    )
    history(
        connection,
        send,
        user=user,
        claimed=[now - timedelta(minutes=5 * n) for n in range(1, 21)],
        account=other.id,
    )
    # What a demotion leaves behind: free, source auto.
    connection.execute(
        "INSERT INTO user_plans (user_id, plan, source, since) VALUES (?, 'free', 'auto', ?)",
        (user, now.isoformat()),
    )

    assert send_worker.claim(connection, send.id, now=now + LATER, settings=config) is None
    row = connection.execute(
        "SELECT hold_reason FROM email_sends WHERE id = ?", (send.id,)
    ).fetchone()
    assert row[0] == "plan_daily_cap"


def test_the_global_cap_is_enforced_again_at_claim(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    user, _, send = queued(connection, tmp_path, now)
    row = connection.execute("SELECT * FROM email_sends WHERE id = ?", (send.id,)).fetchone()
    history(connection, send, user=user, claimed=[now - timedelta(hours=3)], account=None)
    connection.execute("UPDATE email_sends SET sender_account_id = NULL WHERE id != ?", (send.id,))

    hold = sendpolicy.check(
        connection, row, now=now + LATER, plan_cap=20, global_cap=1, university_zone=UTC
    )

    assert hold is not None and hold.reason == "global_daily_cap"
