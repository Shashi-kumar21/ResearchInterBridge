"use client";

// Replies (Phase 11e, ADR-031). Shows each reply's type and why (fixed phrases
// from our rules), never the email text: that stays in Gmail. No polling: one
// fetch when the page opens. Every value is rendered as React text.

import { useEffect, useState } from "react";

import { REPLIES_CHANGED } from "./replies-badge";
import {
  ApiError,
  changeReplyClass,
  listReplies,
  markReplyReviewed,
  prepareReplyResponse,
  type ReplyClass,
  type ReplyItem,
} from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";

import { LoadingPanel, RetryPanel, SignedOutPanel } from "./account-panels";

const LABELS: Readonly<Record<ReplyClass, string>> = {
  positive: "Interested",
  meeting: "Meeting request",
  documents: "Documents requested",
  neutral: "Acknowledged",
  rejection: "Declined",
  out_of_office: "Out of office",
  bounce: "Not delivered",
  stop: "Asked you to stop",
  needs_review: "Needs your review",
};

/** Positive and meeting replies first (task.md §3.12). */
const GROUPS: readonly { readonly title: string; readonly classes: readonly ReplyClass[] }[] = [
  { title: "Interested and meeting requests", classes: ["positive", "meeting"] },
  { title: "Documents requested", classes: ["documents"] },
  { title: "Needs your review", classes: ["needs_review"] },
  { title: "Acknowledged", classes: ["neutral"] },
  { title: "Declined or asked to stop", classes: ["rejection", "stop"] },
  { title: "Out of office", classes: ["out_of_office"] },
  { title: "Not delivered", classes: ["bounce"] },
];

/** Types a student can pick when correcting (a bounce comes from the mail system). */
const CHOICES: readonly ReplyClass[] = ["positive", "meeting", "documents", "neutral", "rejection", "stop", "out_of_office"];

function why(item: ReplyItem): string {
  if (item.reply_class === "bounce") {
    return item.bounce_status ? `Delivery report, status ${item.bounce_status}.` : "Delivery report.";
  }
  if (item.why.length === 0) {
    return item.reply_class === "needs_review"
      ? "Our rules were not sure. Read it in Gmail and choose the type."
      : "Chosen by you.";
  }
  return `Because it said: ${item.why.map((phrase) => `“${phrase}”`).join(", ")}.`;
}

type State = "loading" | "ready" | "signed-out" | "failed";

export function RepliesList() {
  const [state, setState] = useState<State>("loading");
  const [items, setItems] = useState<readonly ReplyItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [prepared, setPrepared] = useState<Readonly<Record<number, number>>>({});
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let cancelled = false;
    listReplies()
      .then((list) => {
        if (!cancelled) {
          setItems(list.replies);
          setState("ready");
        }
      })
      .catch((failure: unknown) => {
        if (cancelled) {
          return;
        }
        if (failure instanceof ApiError && failure.status === 401) {
          setState("signed-out");
          return;
        }
        setError(describeApiError(failure));
        setState("failed");
      });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  function replace(updated: ReplyItem): void {
    setItems((current) => current.map((item) => (item.id === updated.id ? updated : item)));
  }

  function act<T>(action: () => Promise<T>, then: (value: T) => void): void {
    setBusy(true);
    setError(null);
    action()
      .then((value) => {
        then(value);
        window.dispatchEvent(new Event(REPLIES_CHANGED)); // the header badge refreshes (QA p3)
      })
      .catch((failure: unknown) => setError(describeApiError(failure)))
      .finally(() => setBusy(false));
  }

  if (state === "loading") {
    return <LoadingPanel message="Loading your replies…" />;
  }
  if (state === "signed-out") {
    return <SignedOutPanel intro="Replies belong to your account, so sign in first." />;
  }
  if (state === "failed") {
    return (
      <RetryPanel
        message={error ?? "Your replies could not be loaded."}
        onRetry={() => {
          setState("loading");
          setError(null);
          setReload((token) => token + 1);
        }}
      />
    );
  }

  const fresh = items.filter(
    (item) => !item.reviewed && (item.answerable || item.reply_class === "needs_review"),
  ).length;

  return (
    <div className="research-browser replies-list">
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
      {fresh > 0 ? (
        <p className="draft-approved" role="status" data-testid="replies-new">
          {fresh === 1 ? "1 new reply needs" : `${fresh} new replies need`} your attention.
        </p>
      ) : null}
      {items.length === 0 ? (
        <p className="hint">
          No replies yet. Turn on reply tracking for your Gmail account on the <a href="/accounts">Accounts</a>{" "}
          page; replies to emails sent from this app then appear here within about 15 minutes.
        </p>
      ) : null}

      {GROUPS.map((group) => {
        const members = items.filter((item) => group.classes.includes(item.reply_class));
        if (members.length === 0) {
          return null;
        }
        return (
          <section key={group.title} aria-label={group.title}>
            <h2>
              {group.title} ({members.length})
            </h2>
            <ul className="research-list" role="list">
              {members.map((item) => (
                <li key={item.id} className="card" aria-label={`Reply from ${item.professor}`}>
                  <div className="card-head">
                    <h3>{item.professor}</h3>
                    <span className="badge badge-planned">
                      {LABELS[item.reply_class]}
                      {!item.reviewed && item.answerable ? " · new" : ""}
                    </span>
                  </div>
                  <p className="hint">
                    Received {formatDate(item.received_at)}.{" "}
                    {item.return_date ? `Back on ${formatDate(item.return_date)}; your follow-up waits until then. ` : ""}
                    {why(item)}
                  </p>
                  <p className="hint">Read the full reply in Gmail; this app keeps only its type.</p>
                  {item.reply_class !== "bounce" ? (
                    <div className="field">
                      <label htmlFor={`type-${item.id}`}>Type</label>
                      <select
                        id={`type-${item.id}`}
                        value={item.reply_class === "needs_review" ? "" : item.reply_class}
                        disabled={busy}
                        onChange={(event) => {
                          const next = event.target.value as ReplyClass;
                          if (!next) {
                            return;
                          }
                          act(
                            () => changeReplyClass(item.id, next),
                            (updated) => {
                              replace(updated);
                              setNotice(
                                next === "stop" || next === "rejection"
                                  ? `${item.professor} will not be emailed again from your account.`
                                  : `Marked as “${LABELS[next]}”.`,
                              );
                            },
                          );
                        }}
                      >
                        {item.reply_class === "needs_review" ? <option value="">Choose a type…</option> : null}
                        {CHOICES.map((choice) => (
                          <option key={choice} value={choice}>
                            {LABELS[choice]}
                          </option>
                        ))}
                      </select>
                    </div>
                  ) : null}
                  <div className="button-row">
                    {item.answerable ? (
                      prepared[item.id] ? (
                        <a href={`/drafts?draft=${prepared[item.id]}`}>Open the response to review and approve it</a>
                      ) : (
                        <button
                          type="button"
                          className="button"
                          disabled={busy}
                          aria-label={`Write a response to ${item.professor}`}
                          onClick={() =>
                            act(
                              () => prepareReplyResponse(item.id),
                              ({ draft_id, replaced_unapproved }) => {
                                setPrepared((current) => ({ ...current, [item.id]: draft_id }));
                                replace({ ...item, reviewed: true });
                                setNotice(
                                  (replaced_unapproved
                                    ? "Your unapproved response to an earlier reply was set aside; it is kept in the draft's history. "
                                    : "") +
                                    "A response draft is ready in your drafts. Review it and approve it to send; nothing is sent automatically.",
                                );
                              },
                            )
                          }
                        >
                          Write a response
                        </button>
                      )
                    ) : null}
                    {!item.reviewed && (item.answerable || item.reply_class === "needs_review") ? (
                      <button
                        type="button"
                        className="button button-quiet"
                        disabled={busy}
                        onClick={() => act(() => markReplyReviewed(item.id), replace)}
                      >
                        Mark as read
                      </button>
                    ) : null}
                  </div>
                </li>
              ))}
            </ul>
          </section>
        );
      })}
    </div>
  );
}
