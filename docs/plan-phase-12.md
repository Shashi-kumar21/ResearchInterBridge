# Phase 12 plan: dashboard completion and notifications (ADR-033)

Spec: task.md §9 item 12 and §3.14. Phase 11 (#74–#81) is merged. Owner
decisions from 2026-12-19 are in ADR-033.

## Slices (one PR each, stacked)

### 12a: notifications (in-app only)

* **Migration 34, `notifications` table:**
  * columns `id`, `user_id` (cascade), `kind`, `target_type`, `target_id`,
    `created_at` and `read_at`;
  * a unique key on `(user_id, kind, target_type, target_id)`, so an event
    notifies once.
  * It holds no message text, addresses or professor names; the screen looks
    those up from the target.
* **Producers:**
  * Each one runs inside the transaction of the event itself.
  * The kinds are:
    * `reply_answerable`: positive, meeting or documents;
    * `reply_needs_review`;
    * `follow_up_ready`;
    * `send_failed`, `send_bounced` and `send_unknown`;
    * `reply_tracking_lost`, `account_needs_reauth`;
    * `plan_changed`: promoted, demoted or granted.
* **API:**
  * `GET /api/notifications` returns the newest 100.
  * `GET /api/notifications/count` is one COUNT query.
  * `POST /api/notifications/{id}/read` and `POST /api/notifications/read-all`
    are rate-limited.
* **Web:**
  * A header bell replaces the Replies-only badge. It loads once per page and
    refreshes on change, with no polling.
  * `/notifications` lists each one with a link to act on it.
* **Retention:** read notifications are swept after 90 days and unread ones
  after 365.

### 12b: dashboard home

* **`GET /api/dashboard`:** one aggregate endpoint with a bounded number of
  queries (counts only, plus the next 5 deadlines). It covers:
  * profile completeness and confirmed facts;
  * CV versions and pending suggestions;
  * the shortlist and programs with upcoming deadlines;
  * the draft pipeline: drafts, approved, scheduled, sent, failed, bounced,
    closed;
  * positive and meeting replies, neutral, rejections and closed outreach;
  * follow-ups due and pending approval;
  * connected accounts and sender status;
  * the plan and the sending-health reasons (`/api/sending/health`).
* **`/dashboard` page:** signed-in users land here. Each card links to its
  existing screen. Every count says where it came from; nothing is
  estimated.

### 12c: activity and actionable errors

* **Migration 35:** `audit_events.subject_user_id`, nullable and indexed,
  `ON DELETE SET NULL`. The audit row stays a security record after deletion,
  but the link to the student goes.
  * `record_audit_event(..., user_id=...)` is set at the allowlisted call
    sites.
  * Events from before the migration have no subject, and the screen says so.
* **`GET /api/activity`:**
  * The student's own events, from an **allowlist** of actions.
  * Each event carries the action, outcome, time and a link target.
  * **No metadata** is ever returned.
  * Keyset paging returns 50 a page.
* **Actionable errors:** failed, unknown and held sends show what to do
  (reconnect, check the Sent folder, wait for the cap) and link to the fix.

### 12d: settings, export and delete

* **`/settings` page** gathers:
  * the profile basics;
  * consents, with withdrawal where allowed;
  * the connected accounts and reply tracking;
  * the password change;
  * sessions, with sign-out everywhere.
* **Export:** download `GET /api/auth/export` as JSON.
* **Delete (immediate):**
  * The student is offered the export first.
  * They then re-enter the password and type `DELETE`.
  * The existing cascade deletes everything.
  * The session ends, and the page confirms what was deleted.

## Five priorities

* **Latency:**
  * The dashboard makes about 12 indexed COUNT queries.
  * Badge counts are single queries.
  * There's no polling.
* **Data structures:**
  * Notifications are unique per event.
  * Audit rows have a subject link with set-null on delete.
  * Activity uses keyset paging.
* **Security and privacy:**
  * Everything is scoped to the user.
  * Activity comes from an allowlist and carries no metadata.
  * Notifications carry no content.
  * Delete needs the password, and export is offered first.
* **UX:**
  * One home screen with a next action on every card.
  * Errors say what to do.
* **Cost:** in-app only, with no email service; no LLM.

## Process

QA verdicts are also posted on each GitHub PR (Owner decision 2026-12-19).
QA posts them; Dev never approves its own PR.
