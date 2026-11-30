import type { Metadata } from "next";

import { AccountsManager } from "@/components/accounts-manager";
import { SiteHeader } from "@/components/site-header";
import { SuppressionManager } from "@/components/suppression-manager";

export const metadata: Metadata = {
  title: "Email accounts",
  description:
    "Connect the Gmail accounts you send from. Send-only permission, revocable at any time; nothing is sent without your approval.",
};

export default function AccountsPage() {
  return (
    <>
      <SiteHeader />
      <main id="main" className="page">
        <p className="eyebrow">Email accounts</p>
        <h1>Connect the Gmail accounts you send from</h1>
        <p className="page-lead">
          Connect one or more Gmail accounts, then choose which one sends each draft. We only ask
          for permission to send, and you can disconnect at any time.
        </p>
        <noscript>
          <p className="alert">This page needs JavaScript to load your accounts through the API.</p>
        </noscript>
        <AccountsManager />
        <SuppressionManager />
      </main>
    </>
  );
}
