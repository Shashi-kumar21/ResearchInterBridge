"use client";

// The student's own activity (Phase 12c, ADR-033): what happened and when, from
// an allowlist of actions. No internal details are ever returned by the API.

import { useEffect, useState } from "react";

import { ApiError, listActivity, type ActivityEvent } from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";

export const ACTIONS: Readonly<Record<string, string>> = {
  "account.registered": "You created your account.",
  "password.changed": "Your password was changed.",
  "session.created": "You signed in.",
  "session.revoked": "A session was signed out.",
  "session.revoked_all": "You signed out everywhere.",
  "login.failed": "A sign-in attempt failed.",
  "consent.recorded": "A consent choice was recorded.",
  "profile.updated": "Your profile was updated.",
  "profile.fact_confirmed": "You confirmed a fact.",
  "profile.fact_rejected": "You rejected a fact.",
  "document.uploaded": "You uploaded a document.",
  "document.parsed": "A document was read.",
  "document.parse_failed": "A document could not be read.",
  "document.deleted": "A document was deleted.",
  "cv.original_created": "Your original CV was saved.",
  "cv.analysed": "CV suggestions were prepared.",
  "cv.version_approved": "You approved a CV version.",
  "draft.approved": "You approved a draft.",
  "draft.approval_withdrawn": "You withdrew an approval.",
  "email.send_queued": "An email was scheduled.",
  "email.send_cancelled": "An email was not sent.",
  "email.send_resumed": "A paused email was resumed.",
  "email.sends_resumed": "Paused emails were resumed.",
  "email.send_failed": "An email could not be sent.",
  "email.send_unknown": "An email may or may not have been sent.",
  "email_account.connected": "You connected a Gmail account.",
  "email_account.disconnected": "A Gmail account was disconnected.",
  "email_account.needs_reauth": "A Gmail account needed reconnecting.",
  "email_account.reply_tracking": "Reply tracking was turned on or off.",
  "email_account.reply_tracking_lost": "Reply tracking stopped: read permission was removed.",
  "reply.reclassified": "You changed a reply's type.",
  "follow_up.prepared": "A follow-up was prepared.",
  "follow_up.skipped": "You skipped a follow-up.",
  "suppression.added": "An address was added to your do-not-contact list.",
  "suppression.removed": "An address was removed from your do-not-contact list.",
  "plan.granted": "Your sending plan was set.",
  "plan.promoted": "Your sending plan was raised.",
  "plan.demoted": "Your sending plan was lowered.",
};

type State = "loading" | "ready" | "signed-out" | "failed";

export function ActivityList() {
  const [state, setState] = useState<State>("loading");
  const [events, setEvents] = useState<readonly ActivityEvent[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    listActivity()
      .then((page) => {
        if (!cancelled) {
          setEvents(page.events);
          setNext(page.next_before);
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
  }, []);

  if (state === "loading") {
    return <p role="status">Loading your activity…</p>;
  }
  if (state === "signed-out") {
    return (
      <p className="alert">
        <a href="/login">Sign in</a> to see your activity.
      </p>
    );
  }
  if (state === "failed") {
    return (
      <p className="alert" role="alert">
        {error}
      </p>
    );
  }
  return (
    <section aria-label="Activity">
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
      {events.length === 0 ? (
        <p>No activity yet.</p>
      ) : (
        <ol className="research-list">
          {events.map((event) => (
            <li key={event.id}>
              <time dateTime={event.occurred_at}>{formatDate(event.occurred_at)}</time>:{" "}
              {ACTIONS[event.action] ?? "Something changed on your account."}
              {event.outcome !== "success" ? ` (${event.outcome})` : ""}
            </li>
          ))}
        </ol>
      )}
      {next ? (
        <button
          type="button"
          className="button button-quiet"
          disabled={busy}
          onClick={() => {
            setBusy(true);
            listActivity(next)
              .then((page) => {
                setEvents((current) => [...current, ...page.events]);
                setNext(page.next_before);
              })
              .catch((failure: unknown) => setError(describeApiError(failure)))
              .finally(() => setBusy(false));
          }}
        >
          Show earlier activity
        </button>
      ) : null}
      <p className="hint">
        Shows what happened on your account and when. Some events from before this page existed are not
        listed.
      </p>
    </section>
  );
}
