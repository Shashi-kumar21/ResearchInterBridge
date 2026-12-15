"use client";

// The header's count of replies that need the student (task.md §3.12: notify in
// the app). One request when a page opens; no polling. Errors (signed out, API
// down) simply show no badge.

import { useEffect, useState } from "react";

import { countNewReplies } from "@/lib/api";

export function RepliesBadge() {
  const [count, setCount] = useState(0);

  useEffect(() => {
    let cancelled = false;
    countNewReplies()
      .then((result) => {
        if (!cancelled) {
          setCount(result.new_count);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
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
