# Batch review and approval, part 2: the review screen (task.md §3.9, ADR-030)

Branch `feat/batch-review-web`, stacked on #71 (the batch API).

## What changed

* **`/drafts/review`** (`components/batch-review.tsx`):
  1. **Choose** up to 25 shortlisted professors. Professors who already have
     a draft keep it (it is never regenerated over the student's edits); the
     others get a new draft through `/api/batch/generate`.
  2. **Review** each email on its own card:
     * professor, university, verified recipient, sending account and CV;
     * the planned time in both zones, or "needs the professor's timezone";
     * the full subject and body, "Must fix" checks and evidence;
     * **Edit** inline, with explicit "Saving creates a new version and
       clears this draft's approval" copy;
     * **Exclude** or **Include** (it leaves the batch; the draft is not
       deleted).
  3. **Approve N selected:** the confirm dialog lists every
     "Professor — version N". Only those exact pairs are sent to
     `/api/batch/approve`, and each card shows its own result.
  4. **Check the schedule:** the dry run. Its summary, such as "1 will be
     scheduled…; 1 held to the next working day (5 per university per day);
     2 exceed your plan's daily limit…", appears **before** **Schedule all**
     is enabled.
  5. **Schedule all at recommended times:** per-professor results with the
     time in the student's zone.
* The drafts page links to the batch screen. A `.checkbox` style gives a
  44 px touch target.
* **QA nits on #71:**
  * n1: a duplicate `draft_id` in a batch approval is rejected
    (`batch_duplicate_item`, 400);
  * n2: `batch.generate` enforces shortlist membership (per item
    `not_shortlisted`), and the docstring is updated.

## QA checklist

* The dry-run summary appears before **Schedule all**, which stays disabled
  until then (tested).
* The approve confirm lists the exact drafts and versions; excluded drafts
  are neither listed nor sent (tested).
* **Exclude**, and per-card **Edit** with the approval-cleared copy (tested).
* Per-professor results for approve, preview and schedule (tested).
* Escaped text: a `<script>` in a body renders as text and adds no script
  element (tested).
* No polling: no requests while idle (tested).
* Mobile and keyboard: native checkboxes, buttons and labels; a fieldset and
  legend; 44 px targets; status and alert regions.

## Five priorities

* **Latency:** one batched review call per step (about 14 ms server-side for
  25 drafts warm); no polling.
* **Data structures:** the screen keeps only the current versions and
  per-item results.
* **Security:**
  * exact-version approvals;
  * the confirm lists exactly what is approved;
  * shortlist membership and duplicate items are enforced server-side;
  * all text is escaped.
* **UX:**
  * one page for many professors;
  * edits are never lost to regeneration;
  * the student sees what the limits will do before scheduling.
* **Cost:** a static page (`○ /drafts/review`), with no new dependency.

## Tests

* `web/components/batch-review.test.tsx` (5).
* `tests/test_batch.py`: updated for `not_shortlisted` and the duplicate-item
  rejection.
* Totals: vitest 220 passed; lint, typecheck and `next build` clean; ruff clean; `tests/test_batch.py` 6 passed. The full local pytest run was stopped by the machine (low memory), so CI runs the full suite.
