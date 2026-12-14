"use client";

// Connected Gmail accounts (Phase 9d, ADR-027). Tokens never reach the browser:
// the API returns the address, display name and connection time only.

import { useEffect, useRef, useState } from "react";

import {
  ApiError,
  disconnectEmailAccount,
  isGoogleAuthorizationUrl,
  disableReplyTracking,
  enableReplyTracking,
  listEmailAccounts,
  resumeAccountSends,
  startGmailConnection,
  type EmailAccount,
} from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";

import { LoadingPanel, RetryPanel, SignedOutPanel } from "./account-panels";

type LoadState = "loading" | "ready" | "signed-out" | "failed";

/** Sentences for the `gmail_error` codes the OAuth callback redirects with. */
const CALLBACK_ERRORS: Readonly<Record<string, string>> = {
  oauth_denied: "Google sign-in was cancelled. Nothing was connected.",
  oauth_state_invalid: "That sign-in link expired or was opened in another session. Click Connect again.",
  oauth_scope_invalid:
    "Google did not grant permission to send email. Click Connect again and leave “Send email on your behalf” ticked.",
  oauth_email_unverified: "That Google account’s email address is not verified, so it cannot be used.",
  oauth_failed: "Google sign-in did not finish. Please try again.",
  oauth_read_not_granted: "Google did not grant read access, so reply tracking stays off. Sending still works.",
  oauth_wrong_account:
    "You signed in with a different Google account. Use the account you are turning reply tracking on for.",
  email_account_taken:
    "That Gmail account is already connected to another student here. Each Gmail account can belong to one student only.",
  session_expired: "Your session expired during Google sign-in. Sign in again, then connect.",
  rate_limited: "Too many connection attempts. Wait a few minutes, then try again.",
  gmail_disabled: "Gmail connection is turned off on this server.",
  token_unreadable: "The server could not store the connection. Please try again.",
};

/** Read and remove the callback status from the URL, so a reload does not repeat it. */
function takeCallbackStatus(): { readonly notice: string | null; readonly error: string | null } {
  if (typeof window === "undefined") {
    return { notice: null, error: null };
  }
  const url = new URL(window.location.href);
  const connected = url.searchParams.get("gmail");
  const code = url.searchParams.get("gmail_error");
  if (connected === null && code === null) {
    return { notice: null, error: null };
  }
  url.searchParams.delete("gmail");
  url.searchParams.delete("gmail_error");
  window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  if (code !== null) {
    return { notice: null, error: CALLBACK_ERRORS[code] ?? "Google sign-in did not finish. Please try again." };
  }
  const notices: Readonly<Record<string, string>> = {
    connected: "Gmail account connected. You can now pick it on each draft.",
    tracking_on: "Reply tracking is on. New replies to your emails will appear within about 15 minutes.",
  };
  return { notice: notices[connected ?? ""] ?? null, error: null };
}

/** "Send only" when the grant is exactly the send scope (the server refuses anything wider). */
function permissionLabel(account: EmailAccount): string {
  return account.scopes.some((scope) => scope.endsWith("/gmail.send")) ? "Send only" : "No send permission";
}

export function AccountsManager() {
  const [state, setState] = useState<LoadState>("loading");
  const [accounts, setAccounts] = useState<readonly EmailAccount[]>([]);
  const [enabled, setEnabled] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  // Kept in a ref so React's development double-run of effects does not lose it.
  const callbackStatus = useRef<ReturnType<typeof takeCallbackStatus> | null>(null);

  useEffect(() => {
    let cancelled = false;
    // Taken (and removed from the URL) before the list loads; shown with it.
    callbackStatus.current ??= takeCallbackStatus();
    const status = callbackStatus.current;
    listEmailAccounts()
      .then((list) => {
        if (cancelled) {
          return;
        }
        if (status.notice) {
          setNotice(status.notice);
        }
        if (status.error) {
          setError(status.error);
        }
        callbackStatus.current = { notice: null, error: null };
        setAccounts(list.accounts);
        setEnabled(list.enabled);
        setState("ready");
      })
      .catch((failure: unknown) => {
        if (cancelled) {
          return;
        }
        if (failure instanceof ApiError && failure.status === 401) {
          setState("signed-out");
          return;
        }
        setError(describeApiError(failure));
        setState("failed");
      });
    return () => {
      cancelled = true;
    };
  }, [reloadToken]);

  function fail(failure: unknown): void {
    if (failure instanceof ApiError && failure.status === 401) {
      setState("signed-out");
      return;
    }
    setError(describeApiError(failure));
  }

  function connect(): void {
    setBusy(true);
    setError(null);
    startGmailConnection()
      .then(({ authorization_url: url }) => {
        if (!isGoogleAuthorizationUrl(url)) {
          setError("The server returned an unexpected sign-in address, so it was not opened.");
          setBusy(false);
          return;
        }
        // A full-page navigation, not a popup: Google redirects back to this page.
        window.location.assign(url);
      })
      .catch((failure: unknown) => {
        fail(failure);
        setBusy(false);
      });
  }

  function disconnect(account: EmailAccount): void {
    const ok = window.confirm(
      `Disconnect ${account.email}? Access is revoked at Google, drafts that were set to send from this account lose their sender, and any approval on them is cleared.`,
    );
    if (!ok) {
      return;
    }
    setBusy(true);
    setError(null);
    disconnectEmailAccount(account.id)
      .then(() => {
        setAccounts((current) => current.filter((item) => item.id !== account.id));
        setNotice(`${account.email} disconnected and its access revoked.`);
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function trackingOn(account: EmailAccount): void {
    setBusy(true);
    setError(null);
    enableReplyTracking(account.id)
      .then((result) => {
        if (result.authorization_url) {
          if (!isGoogleAuthorizationUrl(result.authorization_url)) {
            setError("The server returned an unexpected sign-in address, so it was not opened.");
            setBusy(false);
            return;
          }
          // Google asks once for read access; the send permission stays.
          window.location.assign(result.authorization_url);
          return;
        }
        setAccounts((current) => current.map((item) => (item.id === account.id ? { ...item, reply_tracking: true } : item)));
        setNotice(`Reply tracking is on for ${account.email}.`);
        setBusy(false);
      })
      .catch((failure: unknown) => {
        fail(failure);
        setBusy(false);
      });
  }

  function trackingOff(account: EmailAccount): void {
    setBusy(true);
    setError(null);
    disableReplyTracking(account.id)
      .then((updated) => {
        setAccounts((current) => current.map((item) => (item.id === account.id ? { ...item, ...updated } : item)));
        setNotice(`Reply tracking is off for ${account.email}. Nothing more will be read; sending still works.`);
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function removeReadPermission(account: EmailAccount): void {
    const ok = window.confirm(
      `Google can only remove read access together with send access. This disconnects ${account.email}; you can then reconnect it for sending only. Approvals on drafts sending from it are cleared. Continue?`,
    );
    if (!ok) {
      return;
    }
    setBusy(true);
    setError(null);
    disconnectEmailAccount(account.id)
      .then(() => {
        setAccounts((current) => current.filter((item) => item.id !== account.id));
        setNotice(`${account.email} was disconnected and all its access revoked. Connect it again to send (send only).`);
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function resumeAll(account: EmailAccount): void {
    setBusy(true);
    setError(null);
    resumeAccountSends(account.id)
      .then(({ resumed }) => {
        setAccounts((current) =>
          current.map((item) => (item.id === account.id ? { ...item, paused_sends: 0 } : item)),
        );
        setNotice(
          resumed === 1
            ? "1 paused email is queued again, with a fresh 60-second undo window."
            : `${resumed} paused emails are queued again, each with a fresh 60-second undo window.`,
        );
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  if (state === "loading") {
    return <LoadingPanel message="Loading your connected accounts…" />;
  }
  if (state === "signed-out") {
    return <SignedOutPanel intro="Connected email accounts belong to your account, so sign in first." />;
  }
  if (state === "failed") {
    return (
      <RetryPanel
        message={error ?? "Your connected accounts could not be loaded."}
        onRetry={() => {
          setState("loading");
          setError(null);
          setReloadToken((token) => token + 1);
        }}
      />
    );
  }

  return (
    <div className="research-browser accounts-manager">
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
      {notice ? (
        <p className="hint" role="status">
          {notice}
        </p>
      ) : null}

      {!enabled ? (
        <p className="alert" role="status">
          Gmail is turned off on this server, so no account can be connected yet. Drafts can still be
          written and approved.
        </p>
      ) : null}

      <section aria-labelledby="accounts-title">
        <h2 id="accounts-title">Gmail accounts</h2>
        {accounts.length === 0 ? (
          <p className="hint">No Gmail account connected yet.</p>
        ) : (
          <ul className="research-list" role="list">
            {accounts.map((account) => (
              <li key={account.id} className="card">
                <div className="card-head">
                  <h3>{account.email}</h3>
                  {account.needs_reauth ? (
                    <span className="badge badge-planned">Reconnect needed</span>
                  ) : (
                    <span className="badge badge-available">{permissionLabel(account)}</span>
                  )}
                </div>
                {account.needs_reauth ? (
                  <p className="hint">
                    Google stopped accepting this connection (for example after a password change or
                    a removed permission). Emails cannot be sent from it until you reconnect.
                  </p>
                ) : null}
                <p className="hint">
                  {account.display_name ? `Shown to professors as “${account.display_name}”. ` : "No display name on this Google account. "}
                  Connected {formatDate(account.connected_at)}.
                </p>
                {typeof account.daily_ceiling === "number" ? (
                  <p className="hint" data-testid={`usage-${account.id}`}>
                    {account.warmup_day
                      ? `Warming up: day ${account.warmup_day} of 7, so up to ${account.daily_ceiling} emails a day from this account for now. New Gmail accounts start slowly to protect your reputation.`
                      : `Fully warmed up: up to ${account.daily_ceiling} emails a day from this account (your plan’s limit).`}{" "}
                    Sent in the last 24 hours: {account.sent_last_24h ?? 0}.
                  </p>
                ) : null}
                {account.paused_sends ? (
                  <p className="alert" role="status">
                    {account.paused_sends === 1 ? "1 email is" : `${account.paused_sends} emails are`} paused
                    because of this account.{" "}
                    {account.needs_reauth ? "Reconnect it, then resume." : "You can resume now."}
                  </p>
                ) : null}
                {enabled && !account.needs_reauth ? (
                  <div className="reply-tracking" data-testid={`tracking-${account.id}`}>
                    <p className="hint">
                      <strong>Reply tracking {account.reply_tracking ? "is on" : "is off"}.</strong>{" "}
                      When on, we check every 15 minutes for replies in conversations you started from
                      this app, plus delivery-failure notices. We keep only the type of reply and why
                      (a fixed phrase from our rules), never the email text. Nothing else in your inbox
                      is read.
                    </p>
                    {account.reply_tracking ? (
                      <button
                        type="button"
                        className="button button-quiet"
                        disabled={busy}
                        aria-label={`Turn off reply tracking for ${account.email}`}
                        onClick={() => trackingOff(account)}
                      >
                        Turn off reply tracking
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="button"
                        disabled={busy}
                        aria-label={`Turn on reply tracking for ${account.email}`}
                        onClick={() => trackingOn(account)}
                      >
                        Turn on reply tracking
                      </button>
                    )}
                    {account.read_permission ? (
                      <button
                        type="button"
                        className="button button-quiet"
                        disabled={busy}
                        aria-label={`Remove read permission for ${account.email}`}
                        onClick={() => removeReadPermission(account)}
                      >
                        Remove read permission
                      </button>
                    ) : null}
                  </div>
                ) : null}
                {account.paused_sends && !account.needs_reauth ? (
                  <button
                    type="button"
                    className="button"
                    disabled={busy}
                    aria-label={`Resume all paused emails from ${account.email}`}
                    onClick={() => resumeAll(account)}
                  >
                    Resume all from this account
                  </button>
                ) : null}
                {account.needs_reauth && enabled ? (
                  <button
                    type="button"
                    className="button"
                    disabled={busy}
                    aria-label={`Reconnect ${account.email}`}
                    onClick={connect}
                  >
                    Reconnect
                  </button>
                ) : null}
                <button
                  type="button"
                  className="button button-quiet"
                  disabled={busy}
                  aria-label={`Disconnect ${account.email}`}
                  onClick={() => disconnect(account)}
                >
                  Disconnect
                </button>
              </li>
            ))}
          </ul>
        )}
        {enabled ? (
          <div className="button-row">
            <button type="button" className="button" disabled={busy} onClick={connect}>
              {accounts.length === 0 ? "Connect a Gmail account" : "Connect another Gmail account"}
            </button>
          </div>
        ) : null}
        <p className="hint">
          We ask Google for permission to send email only. We cannot read your inbox, and nothing
          is sent without your approval of each exact email.
        </p>
      </section>
    </div>
  );
}
