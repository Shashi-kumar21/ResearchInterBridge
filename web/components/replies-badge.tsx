"use client";

// The header's count of replies that need the student (task.md §3.12: notify in
// the app). One request when a page opens, and again after a change on the
// Replies screen; no polling. Errors (signed out, API
// down) simply show no badge.

import { useEffect, useState } from "react";

import { countNewReplies } from "@/lib/api";

/** Fired by the Replies screen after a change, so the badge refreshes (QA p3 on #79). */
export const REPLIES_CHANGED = "rib:replies-changed";

export function RepliesBadge() {
  const [count, setCount] = useState(0);

  useEffect(() => {
    let cancelled = false;
    const load = (): void => {
      countNewReplies()
        .then((result) => {
          if (!cancelled) {
            setCount(result.new_count);
          }
        })
        .catch(() => undefined);
    };
    load();
    window.addEventListener(REPLIES_CHANGED, load);
    return () => {
      cancelled = true;
      window.removeEventListener(REPLIES_CHANGED, load);
    };
  }, []);

  if (count === 0) {
    return null;
  }
  return (
    <span className="badge badge-available" aria-label={`${count} new ${count === 1 ? "reply" : "replies"}`}>
      {count}
    </span>
  );
}
