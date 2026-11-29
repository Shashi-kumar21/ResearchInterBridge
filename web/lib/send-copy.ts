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
};

export const UNKNOWN_OUTCOME =
  "This email may already have been sent. Check your Gmail Sent folder before sending it again.";

/** The status line for a send, given the current time (for the countdown). */
export function describeSend(send: SendRecord, nowMs: number): string {
  switch (send.status) {
    case "queued": {
      const left = secondsUntil(send.send_after, nowMs);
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
    case "send_limit_hour":
      return `You have sent 3 emails in the last hour, the hourly limit.${when}`;
    case "send_limit_day":
      return `You have sent 10 emails in the last 24 hours, the daily limit.${when}`;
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
    default:
      return describeApiError(error);
  }
}
