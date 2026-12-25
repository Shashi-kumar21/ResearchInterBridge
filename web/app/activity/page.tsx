import type { Metadata } from "next";

import { ActivityList } from "@/components/activity-list";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Activity",
  description: "What happened on your account and when: drafts, sending, replies, accounts and plan.",
};

export default function ActivityPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Activity</p>
        <h1>Your activity</h1>
        <p className="page-lead">
          A record of what happened on your account, newest first. It never shows the content of your
          emails or documents.
        </p>
        <noscript>
          <p className="alert">This page needs JavaScript to load your activity through the API.</p>
        </noscript>
        <ActivityList />
      </main>
    </>
  );
}
