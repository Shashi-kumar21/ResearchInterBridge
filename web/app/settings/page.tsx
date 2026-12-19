import type { Metadata } from "next";

import { SettingsPanel } from "@/components/settings-panel";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Settings",
  description: "Download your data or delete your account.",
};

export default function SettingsPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Settings</p>
        <h1>Your data and account</h1>
        <noscript>
          <p className="alert">This page needs JavaScript to talk to the API.</p>
        </noscript>
        <SettingsPanel />
      </main>
    </>
  );
}
