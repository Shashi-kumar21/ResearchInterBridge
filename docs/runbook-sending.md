# Runbook: Gmail sending (ADR-027, ADR-028)

For whoever operates the API. It covers what to set, what to watch, and what
each failure means.

## Settings

| Variable | Meaning |
|---|---|
| `RIB_GMAIL_ENABLED=true` | Turns on connecting accounts and sending. Off by default. |
| `RIB_TOKEN_KEY` / `RIB_TOKEN_OLD_KEYS` | Fernet keys for refresh tokens. Start-up fails without a valid key. Rotate by moving the old key to `RIB_TOKEN_OLD_KEYS`, then running `rotate_tokens`. |
| `RIB_GOOGLE_CLIENT_ID` / `RIB_GOOGLE_CLIENT_SECRET` / `RIB_GOOGLE_REDIRECT_URIS` / `RIB_GMAIL_RETURN_URL` | The OAuth client (Google Cloud project, Testing mode, at most 100 test users). |
| `RIB_SEND_WORKER` (default `true`) | Runs the in-process send worker. Several API processes may each run one: the atomic claim delivers each email once. Set it to `false` only on a process that must never send. |

The send caps come from the student's free plan (ADR-029):
`RIB_PLAN_FREE_DAILY` (20) or `RIB_PLAN_ESTABLISHED_DAILY` (50), plus
`RIB_SEND_GLOBAL_DAILY` (500) for the whole server, over rolling 24 hours.
None may exceed 50 per student. Grant Established with
`python -m research_inter_bridge plan-grant --user-id N --plan established`.

## How a send moves

1. `queued`: the student clicked Send. There are 60 seconds to undo.
2. `sending`: the worker claimed the row and is re-checking and calling Gmail.
3. The row ends in one of these states:
   * `sent`: Gmail returned a message id.
   * `cancelled`: undone, or a send-time check failed; `error_code` says
     which check.
   * `failed`: Gmail refused, or retries ran out.
   * `unknown`: the outcome is not known (see below).

Retries (`gmail_rate_limited`, `gmail_unavailable`) go back to `queued` after
30 s, then after 120 s, with at most 3 attempts. Each attempt re-runs every
check first.

## Shutdown and `unknown`

* A normal shutdown sets the worker's stop event. The current tick finishes,
  with up to 45 s allowed, before the task is cancelled.
* **A forced shutdown, crash or `kill -9` while a row is `sending`** leaves
  that row in `sending`. About a minute after restart, rows older than 5
  minutes become `unknown` (`error_code = interrupted`). That is deliberate:
  Gmail may already have sent the email, so it is never resent automatically.
  The student is told to check their Gmail Sent folder and must confirm
  before sending again.
* To avoid this, stop the process gracefully (SIGTERM) and give it 45
  seconds.

## Alerts to watch (logs)

* `ERROR gmail service misconfigured …`: the Google Cloud project is wrong
  (Gmail API disabled, bad client id or secret). Sends fail with
  `gmail_service_misconfigured`, and student accounts are **not** flagged.
  Fix the project or the env vars; students can then send again.
* `WARNING recovered N interrupted sends as unknown`: see "Shutdown and
  `unknown`" above.
* `WARNING gmail send failed status=… reasons=…`: individual failures. Only
  the status and reasons are logged; never tokens or email text.

## Migration 21: duplicate Google accounts

If migration 21 stops with `duplicate_google_accounts_disconnect_extra_rows_first`,
one Google account is connected to several students (only possible from the
Phase 9 Testing period). Disconnect the extra connections (which revokes
them), keeping the one that belongs to the account's real owner. Then restart.

## Smoke test (Testing mode)

1. Connect your own Gmail on `/accounts`.
2. Approve a draft addressed to yourself and click Send. Watch the 60 s
   countdown, then check that it arrives.
3. In Gmail, open **Show original** and compare `Message-ID` with
   `email_sends.message_id` (QA n3 on #60). Record the result in
   `docs/audit/10c.md`.
4. Send again and undo within 60 s. Nothing should arrive.
