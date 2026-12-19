import type { Metadata } from "next";

import { DashboardHome } from "@/components/dashboard-home";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Dashboard",
  description: "Your profile, CV, shortlist, drafts, sending, replies and follow-ups in one place.",
};

export default function DashboardPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Dashboard</p>
        <h1>Your outreach at a glance</h1>
        <p className="page-lead">
          Every number counts what is stored for your account; nothing is estimated. Each card links to
          where you can act.
        </p>
        <noscript>
          <p className="alert">This page needs JavaScript to load your dashboard through the API.</p>
        </noscript>
        <DashboardHome />
      </main>
    </>
  );
}
