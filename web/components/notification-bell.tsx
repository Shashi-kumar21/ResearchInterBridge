"use client";

// The header's unread-notification count (Phase 12a, ADR-033: in-app only).
// One request when a page opens, and again when the Replies or Notifications
// screen changes something; no polling. Errors show no badge.

import Link from "next/link";
import { useEffect, useState } from "react";

import { countNotifications } from "@/lib/api";
import { NOTIFICATIONS_CHANGED, REPLIES_CHANGED } from "@/lib/events";

export function NotificationBell() {
  const [count, setCount] = useState(0);

  useEffect(() => {
    let cancelled = false;
    const load = (): void => {
      countNotifications()
        .then((result) => {
          if (!cancelled) {
            setCount(result.unread);
          }
        })
        .catch(() => undefined);
    };
    load();
    window.addEventListener(NOTIFICATIONS_CHANGED, load);
    window.addEventListener(REPLIES_CHANGED, load);
    return () => {
      cancelled = true;
      window.removeEventListener(NOTIFICATIONS_CHANGED, load);
      window.removeEventListener(REPLIES_CHANGED, load);
    };
  }, []);

  return (
    <Link href="/notifications" aria-label={count ? `Notifications, ${count} unread` : "Notifications"}>
      Notifications{" "}
      {count > 0 ? (
        <span className="badge badge-available" aria-hidden="true">
          {count}
        </span>
      ) : null}
    </Link>
  );
}
