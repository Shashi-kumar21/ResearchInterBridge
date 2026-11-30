# 10e-fix: bounded status checks and a quiet live region (QA n1 and n2 on #64)

Branch `fix/send-panel-settle`, stacked on #64. Web only.

## What changed

* **n1:** after the undo window, the send panel checks the status up to three
  times: +5 s, +10 s and +20 s after `send_after`. This covers the worker's
  5 s poll and small clock skew.
  * The checks continue while the row is still `queued` (with its countdown
    at 0) or `sending`.
  * After that, a manual **Check status** button appears. There are still no
    automatic loops.
  * The counter is keyed on `id:send_after`, so a retry (a new `send_after`)
    starts a fresh countdown and a fresh set of three checks.
  * A row that is already `sending` when the panel opens is checked the same
    way.
* **n2:** the `role="status"` / `aria-live` region now holds a stable
  sentence ("Queued. It will be sent after the 60-second undo window…"). The
  per-second countdown is a separate `aria-hidden` line, and the Undo
  button's accessible name still carries the seconds left.

## Five priorities

* **Latency and cost:** at most three extra GETs per send, then nothing.
* **UX:** the panel no longer gets stuck on "Sending now…"; screen readers
  are no longer interrupted every second.
* **Security and data structures:** unchanged.

## Tests

* `web/components/send-panel.test.tsx` (17, +2):
  * exactly three bounded checks, then Check status, then nothing more until
    the student clicks;
  * a row already `sending` when the panel opens;
  * the live region text versus the `aria-hidden` countdown.
* Totals: vitest 203 passed; lint and typecheck clean.
