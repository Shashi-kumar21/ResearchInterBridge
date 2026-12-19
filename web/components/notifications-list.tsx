"use client";

// The notifications screen (Phase 12a, ADR-033). Each item says what happened
// and links to where to act. Notifications carry no content; a target that has
// gone since shows as "no longer available".

import { useEffect, useState } from "react";

import {
  ApiError,
  listNotifications,
  readAllNotifications,
  readNotification,
  type NotificationItem,
  type NotificationKind,
} from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";
import { NOTIFICATIONS_CHANGED } from "@/lib/events";

const TEXT: Readonly<Record<NotificationKind, string>> = {
  reply_answerable: "A professor replied with interest, a meeting or a document request.",
  reply_needs_review: "A reply could not be sorted with confidence. Please check its type.",
  follow_up_ready: "A follow-up is ready for your review and approval.",
  send_failed: "An email could not be sent.",
  send_bounced: "An email bounced: the address did not accept it.",
  send_unknown: "An email may or may not have been sent. Check your Gmail Sent folder before retrying.",
  send_cancelled: "A scheduled email was not sent: a check failed when it was due. Open the draft to see why.",
  account_needs_reauth: "A Gmail account needs to be connected again.",
  reply_tracking_lost: "Reply tracking stopped: read permission was removed in Google.",
  plan_changed: "Your sending plan changed.",
};

export function hrefFor(item: NotificationItem): string | null {
  if (!item.available) {
    return null;
  }
  switch (item.kind) {
    case "reply_answerable":
    case "reply_needs_review":
      return "/replies";
    case "follow_up_ready":
      return item.target_id ? `/drafts?draft=${item.target_id}` : "/drafts";
    case "send_failed":
    case "send_bounced":
    case "send_unknown":
    case "send_cancelled":
      return item.draft_id ? `/drafts?draft=${item.draft_id}` : "/drafts";
    default:
      return "/accounts";
  }
}

type State = "loading" | "ready" | "signed-out" | "failed";

export function NotificationsList() {
  const [state, setState] = useState<State>("loading");
  const [items, setItems] = useState<readonly NotificationItem[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    listNotifications()
      .then((result) => {
        if (!cancelled) {
          setItems(result.notifications);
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

  function markRead(ids: readonly number[]): void {
    const now = new Date().toISOString();
    setItems((current) =>
      current.map((item) => (ids.includes(item.id) && !item.read_at ? { ...item, read_at: now } : item)),
    );
    window.dispatchEvent(new Event(NOTIFICATIONS_CHANGED));
  }

  if (state === "loading") {
    return <p role="status">Loading your notifications…</p>;
  }
  if (state === "signed-out") {
    return (
      <p className="alert">
        <a href="/login">Sign in</a> to see your notifications.
      </p>
    );
  }
  if (state === "failed") {
    return <p className="alert" role="alert">{error}</p>;
  }
  const unread = items.filter((item) => !item.read_at).map((item) => item.id);
  return (
    <section aria-labelledby="notifications-title">
      <h2 id="notifications-title" className="visually-hidden">
        Notifications
      </h2>
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
      {items.length === 0 ? (
        <p>Nothing yet. New replies, follow-ups and problems with sending show up here.</p>
      ) : (
        <>
          {unread.length > 0 ? (
            <div className="button-row">
              <button
                type="button"
                className="button button-quiet"
                onClick={() => {
                  readAllNotifications()
                    .then(() => markRead(unread))
                    .catch((failure: unknown) => setError(describeApiError(failure)));
                }}
              >
                Mark all as read
              </button>
            </div>
          ) : null}
          <ul className="research-list" role="list">
            {items.map((item) => {
              const href = hrefFor(item);
              return (
                <li key={item.id} className="card" aria-label={TEXT[item.kind]}>
                  <p>
                    {item.read_at ? null : <span className="badge badge-planned">New</span>} {TEXT[item.kind]}
                  </p>
                  <p className="surface">{formatDate(item.created_at)}</p>
                  {href ? (
                    <a
                      href={href}
                      onClick={() => {
                        if (!item.read_at) {
                          readNotification(item.id)
                            .then(() => markRead([item.id]))
                            .catch(() => undefined);
                        }
                      }}
                    >
                      Open
                    </a>
                  ) : (
                    <p className="hint">No longer available.</p>
                  )}
                </li>
              );
            })}
          </ul>
        </>
      )}
      <p className="hint">
        Notifications appear here when you open the site; we do not send emails or push messages.
      </p>
    </section>
  );
}
