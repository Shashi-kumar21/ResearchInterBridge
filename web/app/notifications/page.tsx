import type { Metadata } from "next";

import { NotificationsList } from "@/components/notifications-list";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Notifications",
  description: "New replies, follow-ups ready for approval and problems with sending, in one list.",
};

export default function NotificationsPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Notifications</p>
        <h1>What needs your attention</h1>
        <p className="page-lead">
          New replies, follow-ups ready for your approval and problems with sending. Each one links to
          where you can act.
        </p>
        <noscript>
          <p className="alert">This page needs JavaScript to load your notifications through the API.</p>
        </noscript>
        <NotificationsList />
      </main>
    </>
  );
}
