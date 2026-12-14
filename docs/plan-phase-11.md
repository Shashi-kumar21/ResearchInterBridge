# Phase 11 plan: replies, bounces, stop requests and one follow-up (ADR-031)

Covers `task.md` §3.12 (reply classification and positive-response workflow),
§3.13 (three-working-day follow-up), §14.3 (suppression from replies and
bounces) and §14.4 (honest reporting). Each slice is one PR into `dev`, with
its own `docs/audit/<slice>.md` covering the five priorities.

## Ground rules

* **Opt-in read scope.** `gmail.readonly` is requested only when a student
  turns on **Reply tracking** for one account. It goes through Google's
  incremental consent (`include_granted_scopes=true`), so the existing
  send-only grant stays.
* **Turning tracking off stops all reading** and deletes the stored cursor.
  It does **not** call Google's revoke, because revoking a token drops the
  whole grant, `gmail.send` included, and would break sending (QA B1 on #74).
  A separate **Remove read permission** action is honest about what it does:
  it disconnects the account (a full revoke) and then offers a send-only
  reconnect.
* **Per-message processing, no mailbox copy.** Only messages in threads we
  sent, or bounce reports that quote one of our Message-IDs, are fetched and
  classified. Everything else is skipped by id and never read past its
  headers.
* **What is stored:**
  * Gmail message and thread ids;
  * the class, confidence and rule ids;
  * the **canonical phrase** from our rule table for each rule that fired
    (never free text from the message), as evidence (QA answer 2 on #74);
  * the received time.

  **No body, no attachment and no other recipient addresses are stored.**
  Logs carry ids only.
* **Explainable rules.** Every classification lists the rules that fired and
  the phrases they matched. Below the confidence threshold, a reply is marked
  **Needs review** and the student picks the class.
* **Never automatic.** Replies and follow-ups are drafts that need fresh
  approval and go through the full Phase 10 send path: caps, timing advice,
  suppression and the undo window.

## Slices

### 11a: consent, thread ids, storage

* `email_sends.gmail_thread_id`: Gmail's send response already returns
  `threadId`, and we store it.
* `connected_email_accounts.reply_tracking`, `history_id` and
  `read_granted_at`. Migration 27 adds these columns.
* `email_replies`:
  * columns: user, send, account, Gmail message id (unique), thread id,
    class, confidence, `rules_json`, `evidence_json`, received_at, reviewed;
  * cascades on account deletion, and is included in the export.
* OAuth:
  * `POST /api/email-accounts/{id}/reply-tracking` starts the incremental
    consent flow;
  * the callback checks that `gmail.readonly` was granted and refuses any
    wider scope;
  * `DELETE` turns tracking off: reading stops and the cursor is deleted,
    with **no** Google revoke.
* Accounts page: a **Reply tracking** switch per account that explains what
  is read and what is kept.

### 11b: the 15-minute check (worker)

* The worker runs each opted-in account at most every 15 minutes:
  * one `users.history.list` call from the stored `historyId`, filtered to
    `messageAdded`;
  * only messages whose `threadId` matches one of our sends, or that look
    like a bounce report, are fetched (`messages.get`, `format=full`);
  * the result is classified and the cursor advanced.
* An expired cursor (HTTP 404) restarts from now, and nothing earlier is
  re-read. Access tokens are kept in memory only, as in 10c, with the same
  error codes. `gmail_reauth_needed` pauses tracking for that account.
* Matching uses `threadId` together with `In-Reply-To` and `References`
  against our stored Message-ID, never the subject alone.
* Each message is processed once: the Gmail message id is unique.
* **Bounces outside our threads (QA n1):** a cheap
  `messages.list?q=from:mailer-daemon newer_than:2d` query per check finds
  delivery reports without reading other messages' headers. Each report is
  matched by the original Message-ID it quotes.
* **Retention (QA n2):** reply rows are kept for 12 months after the send,
  then deleted by the worker's daily sweep. They are also deleted with the
  account.

### 11c: classifier (pure, rules only)

Eight classes are recognised:

| Class | Example signals |
|---|---|
| Positive interest | "happy to", "would be interested", "let's discuss" |
| Meeting invitation | "schedule a call", "available on", a date or time pattern, a calendar link |
| Document request | "send your transcript", "CV", "recommendation letter" |
| Neutral acknowledgement | "thank you for your email", "received" |
| Rejection or no position | "no positions", "not taking interns", "unable to offer" |
| Out of office | `Auto-Submitted: auto-replied`, `X-Autoreply`, `Precedence: auto_reply`, "out of office" |
| Bounce | `multipart/report; report-type=delivery-status`, a mailer-daemon sender, and the `Status:` code (deterministic, see below) |
| Stop request | "do not contact", "remove me", "unsubscribe", "stop emailing" |

* **Explainable:** headers are checked first, then the quoted history is
  stripped, then the student's own text is cut off, and only then do the
  phrase rules run.
* The rules and phrases live in one versioned table. Matches carry
  confidence weights. **Per-class thresholds (QA answer 1):** 0.6 for the
  labelling classes (positive, meeting, documents, neutral, out of office)
  and **0.8 for rejection and stop**, because those have effects. A score
  below the threshold, or a tie, goes to **Needs review** and has **no
  effect**.
* **Bounces are deterministic,** read from the headers (QA B2):
  * only `5.1.1`, `5.1.2`, `5.1.3` and `5.1.10` (the address or domain
    doesn't exist) are a **global** `hard_bounce`;
  * `5.7.x` (policy) and `5.2.2` (mailbox full) mark **that send** as
    bounced, with no suppression;
  * `4.x.x` is a soft bounce, recorded only.
* Out-of-office replies never count as a reply for follow-up purposes.
* **Effects:**
  * a hard bounce (5.1.x as above) adds a global `hard_bounce` suppression;
  * a stop at 0.8 or above adds a **per-student** `stop` suppression
    (ADR-030), which needs migration 28 to extend the CHECK;
  * a rejection at 0.8 or above adds a per-student `rejection`;
  * **traceability (QA B3):** suppressions created by the classifier record
    `source = 'classifier'` and the `reply_id`. **Change class** removes
    exactly those entries, while manual opt-outs and global entries are
    untouched. Migration 28 adds `source` and `reply_id` to
    `suppressed_addresses`;
  * the send's status shows "replied" or "bounced" (§14.4).
* The tests use synthetic replies only, never real professor emails
  (task.md §15). They report precision and recall per class, with the
  failure cases listed.

### 11d: one follow-up after three working days

* A send with no meaningful reply after 3 recipient-local working days (the
  10h calendar, skipping weekends and holidays) gets **one** follow-up draft.
  A meaningful reply means anything except out-of-office.
* The draft is a short template that references the original thread. It is
  sent in the same thread (`In-Reply-To`/`References` and `threadId`) and
  needs fresh approval.
* It is suppressed after any meaningful reply, bounce, rejection or stop, and
  never more than one per professor.
* It obeys the same caps, timing advice and suppression rules as a first
  email, and it **counts toward the plan, account and university caps** (QA
  n3).
* **Out-of-office return date (QA n3):** when an out-of-office reply states
  a return date that the parser can read, the follow-up is moved to after
  that date.
* The full lint applies: the same deliverability checks run before approval.

### 11e: replies screen and response drafts

* **Replies** view:
  * Positive and Meetings lists first, then Documents, Neutral, Rejections
    and Out of office;
  * each item has its class, the rules and phrases as "why", and a
    **Change class** control;
  * **Needs review** has its own list.
* A positive, meeting or document reply offers a context-aware **response
  draft**, built from a template: a meeting reply highlights the proposed
  times, and a document request asks the student to pick the files. It needs
  fresh approval and is never sent automatically.
* The student is notified in the app when a new positive or meeting reply
  arrives.

### 11f: health signals and auto-promotion

* Real health signals now exist: hard bounces, stops and rejections per
  student. Complaints are not visible through the Gmail API, which we state
  honestly.
* After a QA review of the thresholds, `RIB_PLAN_AUTO_PROMOTION` becomes
  usable:
  * at least 14 days since the first send;
  * at least 20 sent;
  * a hard-bounce rate of 5% or less **over the last 50 sends** (QA n5);
  * no stop request in the last 30 days.

## Five priorities

* **Latency:** one history call per account per 15 minutes; message fetches
  only for matching threads; classification in memory in milliseconds.
* **Data structures:**
  * a unique Gmail message id, so each message is processed once;
  * small reply rows with no bodies;
  * a stored history cursor per account.
* **Security and privacy:**
  * read access is opt-in and revocable;
  * nothing outside our threads is read past its headers;
  * no bodies are stored, and logs carry ids only;
  * the export includes the classifications;
  * everything cascades on account deletion.
* **UX:**
  * positive and meeting replies surface first, with a "why" for every class;
  * one follow-up arrives at the right local time;
  * every reply and follow-up needs the student's approval.
* **Cost:**
  * the Gmail API is free at this volume, and no LLM is used;
  * a public launch needs Google's security assessment for `gmail.readonly`,
    as stated in ADR-031.

## QA answers on #74 (built in)

1. **Thresholds are per class:** 0.6 for the labelling classes, 0.8 for
   rejection and stop. Below the threshold a reply goes to Needs review with
   no effect.
2. **Evidence** is the rule id plus the canonical phrase from our table, not
   free context from the message.
