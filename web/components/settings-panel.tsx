"use client";

// Settings (Phase 12d, ADR-033): download your data, and delete your account at
// once. Deletion asks for the password again and for DELETE to be typed, then
// says per Gmail account whether Google access was removed.

import Link from "next/link";
import { useState } from "react";

import { deleteAccount, exportAccount, type DeletionResult } from "@/lib/api";
import { describeApiError } from "@/lib/errors";

const REVOKE_TEXT: Readonly<Record<string, string>> = {
  revoked: "Access removed at Google.",
  failed: "Google did not confirm. Remove access yourself to be sure.",
  timeout: "Google did not answer in time. Remove access yourself to be sure.",
  not_attempted: "Not removed at Google. Remove access yourself.",
};

export function SettingsPanel() {
  const [exporting, setExporting] = useState(false);
  const [password, setPassword] = useState("");
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<DeletionResult | null>(null);

  async function download() {
    setExporting(true);
    setError(null);
    try {
      const data = await exportAccount();
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "research-inter-bridge-data.json";
      link.click();
      URL.revokeObjectURL(url);
    } catch (failure) {
      setError(describeApiError(failure));
    } finally {
      setExporting(false);
    }
  }

  async function remove(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      setDone(await deleteAccount(password));
      setPassword("");
    } catch (failure) {
      setError(describeApiError(failure));
    } finally {
      setBusy(false);
    }
  }

  if (done) {
    const manual = done.accounts.filter((a) => a.result !== "revoked");
    return (
      <section aria-label="Account deleted" role="status">
        <h2>Your account is deleted</h2>
        <p>Your profile, documents, drafts, emails, replies and sessions were removed.</p>
        {done.send_in_flight ? (
          <p className="alert">One email was being sent at that moment and may have gone out.</p>
        ) : null}
        {done.accounts.length > 0 ? (
          <ul className="research-list">
            {done.accounts.map((a) => (
              <li key={a.email}>
                {a.email}: {REVOKE_TEXT[a.result] ?? REVOKE_TEXT.failed}
              </li>
            ))}
          </ul>
        ) : null}
        {manual.length > 0 ? (
          <p>
            <a href={done.google_permissions_url} rel="noopener noreferrer" target="_blank">
              Open your Google account permissions
            </a>
          </p>
        ) : null}
        <p>
          <Link href="/">Back to the start page</Link>
        </p>
      </section>
    );
  }

  const ready = password.length > 0 && typed === "DELETE" && !busy;
  return (
    <>
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
      <section aria-labelledby="export-heading">
        <h2 id="export-heading">Download your data</h2>
        <p>Everything stored about you, as a JSON file. Passwords and Gmail tokens are never included.</p>
        <button type="button" className="button" disabled={exporting} onClick={() => void download()}>
          {exporting ? "Preparing…" : "Download my data"}
        </button>
      </section>
      <section aria-labelledby="delete-heading">
        <h2 id="delete-heading">Delete your account</h2>
        <p>
          This happens at once and cannot be undone. Scheduled emails are cancelled, Gmail access is removed at
          Google, and all your data is deleted. Download your data first if you want a copy.
        </p>
        <form onSubmit={(event) => void remove(event)}>
          <label>
            Your password
            <input
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <label>
            Type DELETE to confirm
            <input value={typed} onChange={(event) => setTyped(event.target.value)} autoComplete="off" />
          </label>
          <button type="submit" className="button button-danger" disabled={!ready}>
            {busy ? "Deleting… this can take up to a minute" : "Delete my account"}
          </button>
        </form>
      </section>
    </>
  );
}
