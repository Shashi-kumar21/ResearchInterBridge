# Batch web fix: dry run resets when the batch changes (QA nit on #72)

Branch `fix/batch-preview-reset`, stacked on #72. Web only.

* **Exclude** and **Include** now clear the dry-run summary, and **Schedule
  all** is disabled again until the student re-runs **Check the schedule**.
  The summary always matches exactly what would be scheduled.
* Five priorities: no extra requests (latency and cost); the student never
  schedules against a stale summary (UX and safety).
* Test: `batch-review.test.tsx` covers exclude, then the preview cleared and
  Schedule disabled, then include and re-check before scheduling.
* Totals: vitest batch-review 5 passed; lint and typecheck clean.
