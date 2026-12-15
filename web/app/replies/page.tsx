import type { Metadata } from "next";

import { RepliesList } from "@/components/replies-list";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Replies",
  description:
    "Professors' replies sorted by type, interested and meeting requests first, with a reason for each. Responses are drafts you approve.",
};

export default function RepliesPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Replies</p>
        <h1>Replies from professors</h1>
        <p className="page-lead">
          Each reply is sorted by type, with the reason. Correct any type; a response is prepared
          as a draft you review and approve. Nothing is sent automatically.
        </p>
        <noscript>
          <p className="alert">This page needs JavaScript to load your replies through the API.</p>
        </noscript>
        <RepliesList />
      </main>
    </>
  );
}
