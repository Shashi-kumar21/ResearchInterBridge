"use client";

// Batch review and approval (task.md §3.9, ADR-030). Every value is rendered
// as React text; nothing uses dangerouslySetInnerHTML. There is no polling:
// each step makes one request and shows every item's final state.

import { useEffect, useMemo, useState } from "react";

import {
  ApiError,
  batchApprove,
  batchGenerate,
  batchPreview,
  batchReview,
  batchSend,
  fetchShortlist,
  listDrafts,
  saveDraft,
  type BatchItem,
  type DraftSummary,
  type ReviewItem,
  type ShortlistEntry,
} from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { bothZones, describeSendError, formatZoned } from "@/lib/send-copy";

import { LoadingPanel, RetryPanel, SignedOutPanel } from "./account-panels";

const MAX_BATCH = 25;

/** Plain sentences for per-item codes (never a raw code on screen). */
const ITEM_TEXT: Readonly<Record<string, string>> = {
  not_shortlisted: "Not on your shortlist.",
  faculty_missing: "This professor is no longer in the cache.",
  draft_missing: "This draft no longer exists.",
  draft_changed: "Changed since you reviewed it; review the latest text and approve again.",
  draft_lint_blocked: "A “Must fix” check blocks approval.",
  draft_recipient_unverified: "The professor’s email is no longer verified.",
  send_not_approved: "Not approved yet.",
  send_limit_day: "Over your plan’s daily limit on that day.",
  university_cap: "Held to the next working day by the 5-per-university limit.",
  send_timezone_needed: "Needs the professor’s timezone; open the draft to choose it.",
  recipient_suppressed: "On the do-not-contact list.",
  send_sender_missing: "Choose a sending Gmail account first.",
  send_reauth_needed: "The sending Gmail account must be reconnected.",
};

function itemText(item: BatchItem): string {
  return (item.code && ITEM_TEXT[item.code]) || item.message || "Could not be processed.";
}

type Stage = "loading" | "ready" | "signed-out" | "failed";

export function BatchReview() {
  const [stage, setStage] = useState<Stage>("loading");
  const [shortlist, setShortlist] = useState<readonly ShortlistEntry[]>([]);
  const [summaries, setSummaries] = useState<readonly DraftSummary[]>([]);
  const [selected, setSelected] = useState<readonly number[]>([]);
  const [items, setItems] = useState<readonly ReviewItem[]>([]);
  const [excluded, setExcluded] = useState<readonly number[]>([]);
  const [results, setResults] = useState<Readonly<Record<number, string>>>({});
  const [editing, setEditing] = useState<{ id: number; subject: string; body: string } | null>(null);
  const [preview, setPreview] = useState<Readonly<Record<string, number>> | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let cancelled = false;
    Promise.all([fetchShortlist("shortlisted"), listDrafts()])
      .then(([list, drafts]) => {
        if (cancelled) {
          return;
        }
        setShortlist(list.items.filter((entry) => entry.target_type === "faculty" && entry.target_name));
        setSummaries(drafts.drafts);
        setStage("ready");
      })
      .catch((failure: unknown) => {
        if (cancelled) {
          return;
        }
        if (failure instanceof ApiError && failure.status === 401) {
          setStage("signed-out");
          return;
        }
        setError(describeApiError(failure));
        setStage("failed");
      });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  const included = useMemo(() => items.filter((item) => !excluded.includes(item.draft_id)), [items, excluded]);
  const approvable = included.filter((item) => !item.approved);
  const approved = included.filter((item) => item.approved);

  function fail(failure: unknown): void {
    if (failure instanceof ApiError && failure.status === 401) {
      setStage("signed-out");
      return;
    }
    setError(describeSendError(failure));
  }

  function loadReview(ids: readonly number[]): Promise<void> {
    return batchReview(ids).then((review) => {
      setItems(review.items);
      setPreview(null);
    });
  }

  function toggle(targetId: number): void {
    setSelected((current) =>
      current.includes(targetId)
        ? current.filter((id) => id !== targetId)
        : current.length >= MAX_BATCH
          ? current
          : [...current, targetId],
    );
  }

  function prepare(): void {
    setBusy(true);
    setError(null);
    setResults({});
    // Professors who already have a draft keep it (never regenerated over edits).
    const existing = new Map(summaries.map((row) => [row.target_id, row.id]));
    const missing = selected.filter((id) => !existing.has(id));
    const reused = selected.flatMap((id) => (existing.has(id) ? [existing.get(id)!] : []));
    (missing.length ? batchGenerate(missing) : Promise.resolve({ items: [] as readonly BatchItem[] }))
      .then((generated) => {
        const failures = generated.items.filter((item) => !item.ok);
        if (failures.length) {
          setNotice(`${failures.length} draft(s) could not be prepared: ${failures.map(itemText).join(" ")}`);
        }
        const ids = [...reused, ...generated.items.flatMap((item) => (item.draft_id ? [item.draft_id] : []))];
        setExcluded([]);
        return ids.length ? loadReview(ids) : undefined;
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function saveEdit(): void {
    if (!editing) {
      return;
    }
    const target = editing;
    setBusy(true);
    setError(null);
    saveDraft(target.id, target.subject, target.body)
      .then(() => loadReview(items.map((item) => item.draft_id)))
      .then(() => {
        setEditing(null);
        setResults((current) => ({ ...current, [target.id]: "Saved as a new version; approve it again." }));
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function approveAll(): void {
    const lines = approvable.map((item) => `• ${item.professor} — version ${item.version_no}`).join("\n");
    if (!window.confirm(`Approve exactly these ${approvable.length} drafts, as written?\n\n${lines}`)) {
      return;
    }
    setBusy(true);
    setError(null);
    batchApprove(approvable.map((item) => ({ draft_id: item.draft_id, version_no: item.version_no })))
      .then((result) => {
        setResults(
          Object.fromEntries(result.items.map((item) => [item.id, item.ok ? "Approved." : itemText(item)])),
        );
        return loadReview(items.map((item) => item.draft_id));
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function runPreview(): void {
    setBusy(true);
    setError(null);
    batchPreview(approved.map((item) => item.draft_id))
      .then((result) => {
        setPreview(result.summary);
        setResults(
          Object.fromEntries(
            result.items.map((item) => [
              item.id,
              item.ok && !item.code && item.send_after
                ? `Will be scheduled for ${formatZoned(item.send_after)} your time.`
                : itemText(item),
            ]),
          ),
        );
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function scheduleAll(): void {
    setBusy(true);
    setError(null);
    batchSend(approved.map((item) => item.draft_id))
      .then((result) => {
        const done = result.items.filter((item) => item.ok).length;
        setNotice(`${done} of ${result.items.length} emails scheduled. Each can be cancelled from its draft until it goes out.`);
        setResults(
          Object.fromEntries(
            result.items.map((item) => [
              item.id,
              item.ok && item.send_after ? `Scheduled for ${formatZoned(item.send_after)} your time.` : itemText(item),
            ]),
          ),
        );
        setPreview(null);
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  if (stage === "loading") {
    return <LoadingPanel message="Loading your shortlist and drafts…" />;
  }
  if (stage === "signed-out") {
    return <SignedOutPanel intro="Batch review uses your shortlist and drafts, so it needs a signed-in account." />;
  }
  if (stage === "failed") {
    return (
      <RetryPanel
        message={error ?? "Your shortlist could not be loaded."}
        onRetry={() => {
          setStage("loading");
          setError(null);
          setReload((token) => token + 1);
        }}
      />
    );
  }

  const previewText = preview
    ? [
        preview.scheduled ? `${preview.scheduled} will be scheduled at each professor’s recommended time` : null,
        preview.university_cap ? `${preview.university_cap} held to the next working day (5 per university per day)` : null,
        preview.send_limit_day ? `${preview.send_limit_day} exceed your plan’s daily limit and will not be scheduled` : null,
        preview.send_timezone_needed ? `${preview.send_timezone_needed} need the professor’s timezone first` : null,
        preview.send_not_approved ? `${preview.send_not_approved} are not approved` : null,
        preview.recipient_suppressed ? `${preview.recipient_suppressed} are on the do-not-contact list` : null,
      ]
        .filter(Boolean)
        .join("; ")
    : null;

  return (
    <div className="research-browser batch-review">
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
      {notice ? (
        <p className="hint" role="status">
          {notice}
        </p>
      ) : null}

      <section aria-labelledby="batch-pick-title">
        <h2 id="batch-pick-title">1. Choose professors (up to {MAX_BATCH})</h2>
        {shortlist.length === 0 ? (
          <p className="hint">
            Your shortlist has no professors yet. <a href="/matches">Shortlist professors</a> first.
          </p>
        ) : (
          <fieldset>
            <legend className="hint">
              {selected.length} selected. Professors who already have a draft keep it; the others get a new one.
            </legend>
            {shortlist.map((entry) => (
              <label key={entry.id} className="checkbox">
                <input
                  type="checkbox"
                  checked={selected.includes(entry.target_id)}
                  disabled={!selected.includes(entry.target_id) && selected.length >= MAX_BATCH}
                  onChange={() => toggle(entry.target_id)}
                />{" "}
                {entry.target_name}
              </label>
            ))}
          </fieldset>
        )}
        <div className="button-row">
          <button type="button" className="button" disabled={busy || selected.length === 0} onClick={prepare}>
            Review {selected.length || ""} drafts
          </button>
        </div>
      </section>

      {items.length ? (
        <section aria-labelledby="batch-review-title">
          <h2 id="batch-review-title">2. Review each email</h2>
          <ul className="research-list" role="list">
            {items.map((item) => {
              const out = excluded.includes(item.draft_id);
              const blocking = item.lint.filter((finding) => finding.level === "block");
              return (
                <li key={item.draft_id} className="card" aria-label={`Draft for ${item.professor}`}>
                  <div className="card-head">
                    <h3>{item.professor}</h3>
                    <span className={`badge ${item.approved ? "badge-available" : "badge-planned"}`}>
                      {out ? "Excluded" : item.approved ? "Approved" : `Version ${item.version_no}`}
                    </span>
                  </div>
                  <p className="hint">
                    {item.university ?? "University unknown"} · To: {item.recipient ?? "no verified email"} · From:{" "}
                    {item.sender_email ?? "no sending account chosen"} · {item.cv_label ?? "no CV attached"}
                  </p>
                  <p className="hint">
                    {item.zone && item.recommended_at
                      ? `Planned: ${bothZones(item.recommended_at, item.zone)}`
                      : "Planned time: needs the professor’s timezone (choose it in the draft)."}
                  </p>
                  {results[item.draft_id] ? (
                    <p className="hint" role="status">
                      {results[item.draft_id]}
                    </p>
                  ) : null}
                  {editing?.id === item.draft_id ? (
                    <div>
                      <div className="field">
                        <label htmlFor={`subject-${item.draft_id}`}>Subject</label>
                        <input
                          id={`subject-${item.draft_id}`}
                          value={editing.subject}
                          maxLength={200}
                          onChange={(event) => setEditing({ ...editing, subject: event.target.value })}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor={`body-${item.draft_id}`}>Message</label>
                        <textarea
                          id={`body-${item.draft_id}`}
                          rows={12}
                          maxLength={10000}
                          value={editing.body}
                          onChange={(event) => setEditing({ ...editing, body: event.target.value })}
                        />
                      </div>
                      <p className="hint">Saving creates a new version and clears this draft’s approval.</p>
                      <div className="button-row">
                        <button type="button" className="button" disabled={busy} onClick={saveEdit}>
                          Save changes
                        </button>
                        <button type="button" className="button button-quiet" disabled={busy} onClick={() => setEditing(null)}>
                          Discard
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <p>
                        <strong>Subject:</strong> {item.subject}
                      </p>
                      <p className="draft-body">{item.body}</p>
                    </>
                  )}
                  {blocking.length ? (
                    <ul className="draft-lint" aria-label="Must fix">
                      {blocking.map((finding) => (
                        <li key={finding.code} className="draft-lint-block">
                          <strong>Must fix: </strong>
                          {finding.message}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                  <details>
                    <summary>Evidence ({item.evidence.length})</summary>
                    <ul>
                      {item.evidence.map((evidence, index) => (
                        <li key={`${index}-${evidence.claim}`}>{evidence.claim}</li>
                      ))}
                    </ul>
                  </details>
                  <div className="button-row">
                    {editing?.id === item.draft_id ? null : (
                      <button
                        type="button"
                        className="button button-quiet"
                        disabled={busy || out}
                        aria-label={`Edit the draft for ${item.professor}`}
                        onClick={() => setEditing({ id: item.draft_id, subject: item.subject, body: item.body })}
                      >
                        Edit
                      </button>
                    )}
                    <button
                      type="button"
                      className="button button-quiet"
                      disabled={busy}
                      aria-label={`${out ? "Include" : "Exclude"} ${item.professor} ${out ? "in" : "from"} this batch`}
                      onClick={() => {
                        setExcluded((current) =>
                          out ? current.filter((id) => id !== item.draft_id) : [...current, item.draft_id],
                        );
                        // The dry run must always match what would be scheduled (QA nit on #72).
                        setPreview(null);
                      }}
                    >
                      {out ? "Include" : "Exclude"}
                    </button>
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}

      {items.length ? (
        <section aria-labelledby="batch-act-title">
          <h2 id="batch-act-title">3. Approve, check, schedule</h2>
          <div className="button-row">
            <button
              type="button"
              className="button"
              disabled={busy || editing !== null || approvable.length === 0}
              onClick={approveAll}
            >
              Approve {approvable.length} selected
            </button>
            <button
              type="button"
              className="button button-quiet"
              disabled={busy || approved.length === 0}
              onClick={runPreview}
            >
              Check the schedule
            </button>
            <button
              type="button"
              className="button"
              disabled={busy || preview === null || approved.length === 0}
              onClick={scheduleAll}
            >
              Schedule all at recommended times
            </button>
          </div>
          {previewText ? (
            <p className="hint" role="status" data-testid="batch-preview">
              Before you schedule: {previewText}.
            </p>
          ) : (
            <p className="hint">Check the schedule first: it shows when each email would go and what the limits will do.</p>
          )}
        </section>
      ) : null}
    </div>
  );
}
