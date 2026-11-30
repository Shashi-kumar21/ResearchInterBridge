# Batch review and approval, part 1: API (task.md §3.9, ADR-030)

Branch `feat/batch-approval-api`, stacked on #70 (10j).

## What changed

* **`batch.py`:**
  * `generate`: at most 25 professors; no network, since drafts are built
    from the shared cache; results per item.
  * `review`: batched (see below).
  * `approve`: exact `(draft_id, version_no)` pairs; one approval per draft;
    idempotent; `batch_id` only in the audit.
  * `preview`: a dry run with a summary such as
    `{"scheduled": 5, "university_cap": 2}`.
  * `send`: `sends.queue` per draft, at the recommended slot or now.
* **`drafts.py`:**
  * `current_drafts()`: current versions and valid approvals for many drafts
    in one query;
  * `lint_version()`: lints an already-loaded version;
  * `duplicates(body_norm_sha256=)`: avoids re-reading the draft;
  * `approve(batch_id=)`.
* **Routes:**
  * `POST /api/batch/generate`;
  * `GET /api/batch/review?ids=1,2,…` (digits and commas only);
  * `POST /api/batch/approve`;
  * `POST /api/batch/send/preview`;
  * `POST /api/batch/send`.

  They sit under `/batch/` so they never clash with `/drafts/{id}`.
  `BATCH_RULE` is 10 calls per 10 minutes per account.
* **ADR-030** records the Owner's decisions:
  * batch approval before Phase 11;
  * an explicit **stop is per-student**, with QA's recommendation of global
    recorded;
  * the warm-up ceiling is the plan limit;
  * batch send schedules at recommended times.

## QA points

1. **Batched review:** no per-draft history load. A trace test checks that no
   `ORDER BY version_no DESC` query runs. The payload is the current text
   only: about 13 KiB for 25 typical drafts, and at most 25 × 10 KB.
2. **Bounded generation:** 25 drafts take about 130 ms locally, with no
   network. The review takes about 14 ms warm. The first review in a process
   also pays a one-time ~0.9 s while the holidays library loads; that is the
   lazy load QA asked for to keep start-up cheap.
3. **Approve:** refuses another student's draft (per item), a stale version
   and a lint-blocked draft. A repeated call is idempotent with no extra audit
   rows. `batch_id` appears only in the audit (tested).
4. **Double click:** a repeated `batch/send` returns the same send ids, and
   the row count is unchanged (tested).
5. **Exclude and edit copy:** in part 2 (web).
6. **`BATCH_RULE`:** 429 after the limit (tested).
7. **ADR-030:** records QA's recommendation of a global stop.
* **Dry run:** predicts the plan-limit refusals and the university holds, and
  writes nothing (tested).

## Five priorities

* **Latency:** a 25-draft review is a handful of batched queries (14 ms
  warm); generation is about 130 ms.
* **Data structures:** set-based queries over current versions; per-item
  result records.
* **Security:**
  * exact-version approvals only, with no blanket approval;
  * ownership is checked per item;
  * the batch rate limit prevents scripted loops;
  * the `ids` query is strictly validated.
* **UX:** clear per-item outcomes and a dry run before scheduling.
* **Cost:** no new dependency or service.

## Tests

* `tests/test_batch.py` (6).
* Totals: pytest 1266 passed, 2 skipped; ruff clean. No web changes in this part.
