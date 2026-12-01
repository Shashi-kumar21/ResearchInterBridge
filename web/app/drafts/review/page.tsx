import type { Metadata } from "next";

import { BatchReview } from "@/components/batch-review";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Review several drafts",
  description:
    "Review many professors' drafts on one page, edit or exclude any, approve exactly the ones you choose, and schedule them at each professor's recommended time.",
};

export default function BatchReviewPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Email drafts</p>
        <h1>Review several drafts at once</h1>
        <p className="page-lead">
          Every email is still personal and approved exactly as written. Approval covers only the
          drafts you select, at the versions you see; any later change clears it.
        </p>
        <noscript>
          <p className="alert">This page needs JavaScript to load your drafts through the API.</p>
        </noscript>
        <BatchReview />
      </main>
    </>
  );
}
