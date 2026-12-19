# Phase 12 plan: dashboard completion and notifications (ADR-033)

Spec: task.md §9 item 12 and §3.14. Phase 11 (#74–#81) is merged. Owner
decisions from 2026-12-19 are in ADR-033.

## Slices (one PR each, stacked)

### 12a: notifications (in-app only)

* **Migration 34, `notifications` table:**
  * columns `id`, `user_id` (cascade), `kind`, `target_type`, `target_id`,
    `event_key`, `created_at` and `read_at`;
  * a unique key on `(user_id, kind, event_key)` (QA B1 on #82). It is keyed
    on the event, not the target, so a repeat event notifies again:

    | Kinds | `event_key` | On repeat |
    | --- | --- | --- |
    | `reply_answerable`, `reply_needs_review` | reply id | new event = new row |
    | `follow_up_ready` | follow-up's original send id | new row per email |
    | `send_failed`, `send_bounced`, `send_unknown` | send id | new row per send |
    | `account_needs_reauth`, `reply_tracking_lost` | account id + the audit row id of the change | new row per occurrence |
    | `plan_changed` | the `plan.*` audit row id | new row per change |

    A retry of the same event (same key) is a no-op. Tests check that a
    repeat notifies again, for every kind.
  * It holds no message text, addresses or professor names; the screen looks
    those up from the target.
  * **When the target is gone** (reply sweep, draft or account deletion), a
    notification shows "no longer available". Account deletion removes every
    notification by cascade (QA n1).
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
  queries (counts only, plus the next 5 deadlines). A test counts the
  statements with `set_trace_callback`, as in #80 (QA n2). Sources:
  * profile, facts: `profiles`, `profile_facts`;
  * CV: `cv_versions`, `cv_suggestions`;
  * shortlist, deadlines: `shortlists`, `programs`;
  * pipeline: `email_drafts`, `email_approvals`, `email_sends` (status, kind);
  * replies: `email_replies` (current class);
  * follow-ups: `follow_ups`;
  * accounts: `connected_email_accounts`;
  * plan: `user_plans` plus `send_health.measure`.

  It covers:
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
  `ON DELETE SET NULL`.
  * `record_audit_event(..., user_id=...)` is set at the allowlisted call
    sites.
  * **Backfill** (QA A1): rows with actor `user:N` get `subject_user_id = N`
    when that user exists, so most earlier events appear in Activity. Only
    earlier *system*-actor events stay unlinked, and the screen says so.
  * **After deletion:** the audit row stays as a security record. It keeps
    pseudonymous ids (`user:N` actors, `user_id` in metadata, target ids)
    that point to no one, with no personal data. ADR-033 says exactly this.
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
* **Delete (immediate)** (QA B2 on #82):
  1. The student is offered the export first. They re-enter the password and
     type `DELETE`. The route is rate-limited like sign-in, and wrong
     passwords count toward the limit.
  2. **Sends:**
     * Queued, paused and scheduled sends are cancelled with the account by
       the cascade, and the worker re-checks at claim.
     * A send already `sending` (claimed in the last few seconds) is allowed
       to finish. Deletion waits up to 30 seconds for it. If it is still
       `sending`, deletion goes ahead and the confirmation says "one email
       may already have been delivered".
  3. **Google access:**
     * Google's token revoke endpoint is called for each connected account,
       best effort, with a 5-second timeout. It never blocks the deletion.
     * This removes `gmail.send`, and `gmail.readonly` if reply tracking
       was on.
  4. The cascade deletes everything else, and the session ends.
  5. **The confirmation page** says what was deleted, and for each account
     whether Google access was revoked. If not, it links to Google's
     third-party permissions page so the student can remove it.
  6. Tests cover every network call, mocked: revoke success, failure and
     timeout.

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
  * Delete needs the password (rate-limited), offers the export first and
    revokes Google access.
* **UX:**
  * One home screen with a next action on every card.
  * Errors say what to do.
* **Cost:** in-app only, with no email service; no LLM.

## Process

The Owner decided on 2026-12-19 that QA verdicts are also posted on each
GitHub PR. QA starts once the Owner confirms this to QA directly. Dev never
approves its own PR.
