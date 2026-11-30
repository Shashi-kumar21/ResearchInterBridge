"use client";

// Send, undo and status for one approved draft (Phase 10e, ADR-028).
// No polling loop: the list is fetched when the panel opens, the 60-second
// countdown is computed locally, and the status is fetched once after the
// undo window ends (plus a manual "Check status" button).

import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  listDraftSends,
  sendDraft,
  undoSend,
  type SendRecord,
  type SendStatus,
} from "@/lib/api";
import { describeSend, describeSendError, secondsUntil, UNKNOWN_OUTCOME } from "@/lib/send-copy";

/** Wait this long after `send_after` before the single status fetch. */
const SETTLE_MS = 5000;

interface Props {
  readonly draftId: number;
  /** The approved version number, or null when the draft is not approved. */
  readonly approvedVersion: number | null;
  /** Unsaved edits or another request in flight. */
  readonly locked: boolean;
  /** Tells the studio the latest status, for the per-draft badge. */
  readonly onStatus: (status: SendStatus | null) => void;
  /** The session expired. */
  readonly onSignedOut: () => void;
}

export function SendPanel({ draftId, approvedVersion, locked, onStatus, onSignedOut }: Props) {
  const [sends, setSends] = useState<readonly SendRecord[]>([]);
  const [allowance, setAllowance] = useState<{ hour_left: number; day_left: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [loadToken, setLoadToken] = useState(0);

  const latest = sends[0] ?? null;

  const fail = useCallback(
    (failure: unknown) => {
      if (failure instanceof ApiError && failure.status === 401) {
        onSignedOut();
        return;
      }
      setError(describeSendError(failure));
    },
    [onSignedOut],
  );

  // One fetch when the panel opens, after a send or undo, or on "Check status".
  useEffect(() => {
    let cancelled = false;
    listDraftSends(draftId)
      .then((list) => {
        if (cancelled) {
          return;
        }
        setSends(list.sends);
        setAllowance(list.allowance);
        setNow(Date.now());
        onStatus(list.sends[0]?.status ?? null);
      })
      .catch((failure: unknown) => {
        if (!cancelled) {
          fail(failure);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [draftId, loadToken, fail, onStatus]);

  // While queued: tick the countdown every second (local only), then fetch once.
  const queuedUntil = latest?.status === "queued" ? latest.send_after : null;
  useEffect(() => {
    if (queuedUntil === null) {
      return;
    }
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    const wait = Math.max(0, new Date(queuedUntil).getTime() - Date.now()) + SETTLE_MS;
    const settle = window.setTimeout(() => setLoadToken((token) => token + 1), wait);
    return () => {
      window.clearInterval(tick);
      window.clearTimeout(settle);
    };
  }, [queuedUntil]);

  function act(action: () => Promise<SendRecord>): void {
    setBusy(true);
    setError(null);
    action()
      .then(() => setLoadToken((token) => token + 1))
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function send(): void {
    setBusy(true);
    setError(null);
    sendDraft(draftId)
      .catch((failure: unknown) => {
        if (failure instanceof ApiError && failure.code === "send_outcome_unknown") {
          const again = window.confirm(
            `${UNKNOWN_OUTCOME}\n\nSend it again anyway? Only do this if it is not in your Sent folder.`,
          );
          if (again) {
            return sendDraft(draftId, true);
          }
          return null;
        }
        throw failure;
      })
      .then((result) => {
        if (result) {
          setLoadToken((token) => token + 1);
        }
      })
      .catch(fail)
      .finally(() => setBusy(false));
  }

  if (approvedVersion === null && latest === null) {
    return null;
  }

  const live =
    latest !== null &&
    latest.version_no === approvedVersion &&
    (latest.status === "queued" || latest.status === "sending" || latest.status === "sent");
  const capped = allowance !== null && (allowance.hour_left === 0 || allowance.day_left === 0);
  const canSend = approvedVersion !== null && !live;
  const countdown = latest?.status === "queued" ? secondsUntil(latest.send_after, now) : 0;

  return (
    <section className="send-panel" aria-labelledby="send-title">
      <h3 id="send-title">Send</h3>
      {error ? (
        <p className="alert" role="alert">
          {error}
        </p>
      ) : null}
      {latest ? (
        <p className={latest.status === "unknown" ? "alert" : "hint"} role="status" aria-live="polite">
          {describeSend(latest, now)}
        </p>
      ) : null}
      {latest?.status === "queued" ? (
        <div className="button-row">
          <button
            type="button"
            className="button"
            disabled={busy}
            aria-label={countdown > 0 ? `Undo send (${countdown} seconds left)` : "Undo send"}
            onClick={() => act(() => undoSend(latest.id))}
          >
            Undo
          </button>
        </div>
      ) : null}
      {latest?.status === "sending" ? (
        <div className="button-row">
          <button
            type="button"
            className="button button-quiet"
            disabled={busy}
            onClick={() => setLoadToken((token) => token + 1)}
          >
            Check status
          </button>
        </div>
      ) : null}
      {canSend ? (
        <>
          {allowance ? (
            <p className="hint">
              You can send {allowance.hour_left} more this hour and {allowance.day_left} more today.
            </p>
          ) : null}
          <div className="button-row">
            <button
              type="button"
              className="button"
              disabled={busy || locked || capped}
              onClick={send}
            >
              {latest?.status === "unknown" ? "Send again…" : "Send this email"}
            </button>
          </div>
          <p className="hint">
            After you click Send you have 60 seconds to undo. Every check runs again just before it
            goes out.
          </p>
          {capped ? <p className="hint">You have reached a sending limit; try again later.</p> : null}
        </>
      ) : null}
    </section>
  );
}
