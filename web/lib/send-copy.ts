/**
 * One sentence for every send status, failure code and send API error (Phase 10e).
 * Kept in one tested place so the studio never shows a raw code.
 */

import { ApiError, type SendRecord } from "./api";
import { describeApiError } from "./errors";
import { formatDate } from "./format";

/** "14:05" in the viewer's local time, without locale formatting. */
export function formatClock(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/**
 * "Mon 11 Jan, 09:00" in a given IANA zone (or the viewer's zone when omitted).
 * A fixed `en-GB` locale keeps the text identical on every machine.
 */
export function formatZoned(value: string | Date, zone?: string): string {
  const date = typeof value === "string" ? new Date(value) : value;
  return new Intl.DateTimeFormat("en-GB", {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    ...(zone ? { timeZone: zone } : {}),
  }).format(date);
}

/** "Mon 11 Jan, 09:00 their time (Mon 11 Jan, 13:30 your time)". */
export function bothZones(value: string | Date, zone: string): string {
  return `${formatZoned(value, zone)} their time (${formatZoned(value)} your time)`;
}

/** Seconds left until `sendAfter`, never negative. */
export function secondsUntil(sendAfter: string, nowMs: number): number {
  const due = new Date(sendAfter).getTime();
  return Number.isNaN(due) ? 0 : Math.max(0, Math.ceil((due - nowMs) / 1000));
}

const UNSENT: Readonly<Record<string, string>> = {
  undone: "You undid this send. Nothing was sent.",
  draft_changed: "Not sent: the draft changed after you clicked Send. Review it and approve it again.",
  approval_withdrawn: "Not sent: you withdrew the approval.",
  draft_recipient_unverified: "Not sent: the professor’s email address is no longer verified.",
  send_sender_missing:
    "Not sent: the sending Gmail account was disconnected. Choose another account and approve again.",
  send_reauth_needed:
    "Not sent: Google asked you to reconnect this Gmail account. Reconnect it on the Accounts page, then send again.",
  gmail_reauth_needed:
    "Not sent: Google asked you to reconnect this Gmail account. Reconnect it on the Accounts page, then send again.",
  sender_name_missing: "Not sent: add your name to your profile so the professor sees who is writing.",
  draft_lint_blocked: "Not sent: a deliverability check now blocks this email. Fix it and approve again.",
  gmail_rate_limited: "Not sent: Gmail’s sending limit was reached. Try again later.",
  gmail_unavailable: "Not sent: Gmail did not answer after three tries. Try again later.",
  gmail_rejected: "Not sent: Gmail rejected this email. Check the recipient address and the attachment.",
  gmail_service_misconfigured:
    "Not sent: sending is unavailable on this server right now. The operator has been alerted.",
  mime_invalid: "Not sent: the email could not be built (an address or the subject is invalid).",
  cv_pdf_too_large: "Not sent: your CV is too long to attach as a PDF. Shorten it and approve again.",
  cv_pdf_empty: "Not sent: the attached CV has no content.",
  internal_error: "Not sent because of an unexpected error. Try again.",
  recipient_suppressed: "Not sent: this address is on the do-not-contact list and can never be emailed again.",
  follow_up_suppressed: "Not sent: the professor has already replied, or asked not to be contacted.",
  follow_up_unverified:
    "Not sent: replies could not be checked recently, so we could not be sure there was no reply. Try again in a little while.",
  follow_up_already_sent:
    "Not sent: a follow-up to this email has already been sent, or may have been. Check your Gmail Sent folder.",
  follow_up_skipped: "You skipped this follow-up. Nothing was sent.",
};

/** Where to fix a send that did not go out (Phase 12c, actionable errors). */
const FIXES: Readonly<Record<string, { readonly href: string; readonly label: string }>> = {
  send_reauth_needed: { href: "/accounts", label: "Reconnect the Gmail account" },
  gmail_reauth_needed: { href: "/accounts", label: "Reconnect the Gmail account" },
  send_sender_missing: { href: "/accounts", label: "Choose a Gmail account" },
  sender_name_missing: { href: "/onboarding", label: "Add your name to your profile" },
  cv_pdf_too_large: { href: "/cv", label: "Shorten your CV" },
  cv_pdf_empty: { href: "/cv", label: "Check your CV" },
  follow_up_suppressed: { href: "/replies", label: "See the professor's reply" },
};

export const GMAIL_SENT_URL = "https://mail.google.com/mail/u/0/#sent";

/** A link to where the problem behind this send can be fixed, if there is one. */
export function fixFor(send: SendRecord): { readonly href: string; readonly label: string } | null {
  if (send.status === "unknown") {
    return { href: GMAIL_SENT_URL, label: "Open your Gmail Sent folder" };
  }
  if (["failed", "cancelled", "paused"].includes(send.status)) {
    return FIXES[send.error_code ?? ""] ?? null;
  }
  return null;
}

/** Why a due send is waiting (Phase 10g guardrails). */
const HOLDS: Readonly<Record<string, string>> = {
  spacing: "emails from one Gmail account go out at least 90 seconds apart.",
  account_ceiling: "this Gmail account has reached today’s limit (new accounts warm up over a week).",
  university_cap: "at most 5 emails per university per day.",
  plan_daily_cap: "you have reached today’s limit for your plan.",
  global_daily_cap: "the service has reached today’s sending limit.",
};

export const UNKNOWN_OUTCOME =
  "This email may already have been sent. Check your Gmail Sent folder before sending it again.";

/** The status line for a send, given the current time (for the countdown). */
export function describeSend(send: SendRecord, nowMs: number, zone?: string | null): string {
  switch (send.status) {
    case "queued": {
      const left = secondsUntil(send.send_after, nowMs);
      const held = send.hold_reason ? HOLDS[send.hold_reason] : undefined;
      if (held) {
        const until = zone ? bothZones(send.send_after, zone) : `${formatZoned(send.send_after)} your time`;
        return `Held until ${until}: ${held} You can still cancel.`;
      }
      if (send.attempts > 0) {
        return `Gmail was busy. Retrying automatically in ${left} s. You can still undo.`;
      }
      return left > 0 ? `Sending in ${left} s. You can still undo.` : "Sending now…";
    }
    case "sending":
      return "Sending now…";
    case "sent":
      return `Sent on ${formatDate(send.updated_at)}. It is in your Gmail Sent folder.`;
    case "unknown":
      return UNKNOWN_OUTCOME;
    case "paused":
      return `Paused. ${UNSENT[send.error_code ?? ""]?.replace(/^Not sent: /, "") ?? "Resume it when the problem is fixed."}`;
    default:
      return UNSENT[send.error_code ?? ""] ?? "Not sent. Try again.";
  }
}

/** One sentence for an error from the send, list or undo routes. */
export function describeSendError(error: unknown, nowMs: number = Date.now()): string {
  if (!(error instanceof ApiError)) {
    return describeApiError(error);
  }
  const at = error.retryAfterSeconds ? formatClock(new Date(nowMs + error.retryAfterSeconds * 1000)) : null;
  const when = at ? ` You can send again at ${at}.` : " Try again later.";
  switch (error.code) {
    case "send_limit_day":
      return `You have reached your plan’s daily sending limit.${when}`;
    case "send_limit_global":
      return `The service has reached today’s sending limit.${when}`;
    case "rate_limited":
      return `Too many requests.${when}`;
    case "send_not_approved":
      return "Approve this exact version before sending it.";
    case "send_sender_missing":
      return "Choose the Gmail account to send from, then approve again.";
    case "send_reauth_needed":
      return "Google asked you to reconnect this Gmail account. Reconnect it on the Accounts page.";
    case "gmail_disabled":
      return "Sending is turned off on this server.";
    case "too_late":
      return "Too late to undo: this email is already being sent.";
    case "send_already_undone":
      return "This send was already undone.";
    case "send_outcome_unknown":
      return UNKNOWN_OUTCOME;
    case "recipient_suppressed":
      return "This address is on the do-not-contact list (an opt-out, bounce or stop request) and can never be emailed again.";
    default:
      return describeApiError(error);
  }
}
