"use client";

// Send, undo and status for one approved draft (Phase 10e, ADR-028).
// No polling loop: the list is fetched when the panel opens and the 60-second
// countdown is computed locally. After the undo window the status is checked
// at most three times (+5 s, +10 s, +20 s, because the worker polls every 5 s),
// then a manual "Check status" button takes over.

import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  confirmDraftTimezone,
  getDraftTiming,
  listDraftSends,
  resumeSend,
  sendDraft,
  undoSend,
  type SendList,
  type SendRecord,
  type SendStatus,
  type SendTiming,
} from "@/lib/api";
import {
  bothZones,
  describeSend,
  describeSendError,
  fixFor,
  formatZoned,
  secondsUntil,
  UNKNOWN_OUTCOME,
} from "@/lib/send-copy";

/** Delays of the bounded status checks after `send_after` (QA n1 on #64). */
const SETTLE_MS = [5000, 10000, 20000] as const;
/** Only tick a visible countdown when the send is this close. */
const COUNTDOWN_MS = 120_000;
/** Browsers fire longer timeouts immediately (2^31 - 1 ms is about 24.8 days). */
const MAX_TIMEOUT_MS = 2_147_483_647;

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
  const [allowance, setAllowance] = useState<SendList["allowance"] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [loadToken, setLoadToken] = useState(0);
  // Settle checks done for one queued row and schedule ("id:send_after").
  const [checks, setChecks] = useState<{ key: string; count: number }>({ key: "", count: 0 });
  const [timing, setTiming] = useState<SendTiming | null>(null);
  const [zoneChoice, setZoneChoice] = useState("");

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

  // The professor's local time and the recommended slot, fetched once (advice only).
  useEffect(() => {
    let cancelled = false;
    getDraftTiming(draftId)
      .then((value) => {
        if (!cancelled) {
          setTiming(value);
          setZoneChoice(value.suggested_zone ?? "");
        }
      })
      .catch(() => {
        // Timing is optional advice: without it the panel simply offers Send.
      });
    return () => {
      cancelled = true;
    };
  }, [draftId]);

  // While queued or sending: tick the countdown locally, then check the status
  // a bounded number of times after the undo window.
  const pending = latest !== null && (latest.status === "queued" || latest.status === "sending") ? latest : null;
  const pendingKey = pending ? `${pending.id}:${pending.send_after}` : "";
  const pendingDue = pending ? new Date(pending.send_after).getTime() : 0;
  const settled = checks.key === pendingKey ? checks.count : 0;
  useEffect(() => {
    if (!pendingKey) {
      return;
    }
    const before = Date.now() < pendingDue;
    // A scheduled send days away shows a fixed time; only the last two minutes tick.
    const near = before && pendingDue - Date.now() <= COUNTDOWN_MS;
    const tick = near ? window.setInterval(() => setNow(Date.now()), 1000) : undefined;
    let settle: number | undefined;
    const wait = (before ? pendingDue - Date.now() : 0) + (SETTLE_MS[settled] ?? 0);
    if (settled < SETTLE_MS.length && wait <= MAX_TIMEOUT_MS) {
      settle = window.setTimeout(() => {
        setNow(Date.now());
        setChecks({ key: pendingKey, count: settled + 1 });
        setLoadToken((token) => token + 1);
      }, wait);
    }
    return () => {
      window.clearInterval(tick);
      window.clearTimeout(settle);
    };
  }, [pendingKey, pendingDue, settled]);

  function act(action: () => Promise<SendRecord>): void {
    setBusy(true);
    setError(null);
    action()
      .then(() => setLoadToken((token) => token + 1))
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function saveZone(): void {
    if (!zoneChoice) {
      return;
    }
    setBusy(true);
    setError(null);
    confirmDraftTimezone(draftId, zoneChoice)
      .then(setTiming)
      .catch(fail)
      .finally(() => setBusy(false));
  }

  function send(when: "now" | "recommended" = "now"): void {
    setBusy(true);
    setError(null);
    sendDraft(draftId, false, when)
      .catch((failure: unknown) => {
        if (failure instanceof ApiError && failure.code === "send_outcome_unknown") {
          const again = window.confirm(
            `${UNKNOWN_OUTCOME}\n\nSend it again anyway? Only do this if it is not in your Sent folder.`,
          );
          if (again) {
            return sendDraft(draftId, true, when);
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
  const capped = allowance !== null && allowance.day_left === 0;
  const canSend = approvedVersion !== null && !live;
  const countdown = latest?.status === "queued" ? secondsUntil(latest.send_after, now) : 0;
  // A send scheduled for the recommended slot (more than two minutes away).
  const scheduled =
    latest?.status === "queued" && !latest.hold_reason && countdown * 1000 > COUNTDOWN_MS;
  const zone = timing?.zone ?? null;
  const advice = timing?.advice_now ?? [];
  const recommendedAt = timing?.recommended_at ?? null;
  // The bounded checks are used up and it is still not settled: offer a manual check.
  const stuck = pending !== null && countdown === 0 && settled >= SETTLE_MS.length;
  // The live region gets a stable sentence; the per-second countdown is shown
  // separately, outside it, so screen readers are not interrupted (QA n2 on #64).
  const liveText =
    latest === null
      ? null
      : scheduled
        ? `Scheduled for ${zone ? bothZones(latest.send_after, zone) : formatZoned(latest.send_after)}. You can cancel it until then.`
        : latest.status === "queued" && countdown > 0
        ? latest.attempts > 0
          ? "Gmail was busy; it will retry automatically. You can still undo."
          : "Queued. It will be sent after the 60-second undo window. You can still undo."
        : describeSend(latest, now, zone);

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
          {liveText}
        </p>
      ) : null}
      {latest && fixFor(latest) ? (
        <p>
          <a
            href={fixFor(latest)?.href}
            {...(fixFor(latest)?.href.startsWith("http") ? { rel: "noopener noreferrer", target: "_blank" } : {})}
          >
            {fixFor(latest)?.label}
          </a>
        </p>
      ) : null}
      {latest?.status === "queued" && countdown > 0 && !scheduled ? (
        <p className="hint" aria-hidden="true" data-testid="send-countdown">
          {describeSend(latest, now)}
        </p>
      ) : null}
      {latest?.status === "queued" ? (
        <div className="button-row">
          <button
            type="button"
            className="button"
            disabled={busy}
            aria-label={
              scheduled ? "Cancel scheduled send" : countdown > 0 ? `Undo send (${countdown} seconds left)` : "Undo send"
            }
            onClick={() => act(() => undoSend(latest.id))}
          >
            {scheduled ? "Cancel scheduled send" : "Undo"}
          </button>
        </div>
      ) : null}
      {latest?.status === "paused" ? (
        <div className="button-row">
          <button type="button" className="button" disabled={busy} onClick={() => act(() => resumeSend(latest.id))}>
            Resume
          </button>
          <button type="button" className="button button-quiet" disabled={busy} onClick={() => act(() => undoSend(latest.id))}>
            Cancel
          </button>
          <a href="/accounts">Reconnect or manage accounts</a>
        </div>
      ) : null}
      {stuck ? (
        <div className="button-row">
          <button
            type="button"
            className="button button-quiet"
            disabled={busy}
            onClick={() => {
              setNow(Date.now());
              setLoadToken((token) => token + 1);
            }}
          >
            Check status
          </button>
        </div>
      ) : null}
      {canSend ? (
        <>
          {allowance ? (
            <p className="hint">
              You can send {allowance.day_left} more today ({allowance.plan === "established" ? "Established" : "Free"}{" "}
              plan: {allowance.daily_cap} a day, always free).
            </p>
          ) : null}
          {zone && timing?.recipient_now ? (
            <p className="hint">
              Professor’s local time: {formatZoned(timing.recipient_now, zone)} ({zone}).
            </p>
          ) : null}
          {!zone && timing && timing.zone_options.length > 0 ? (
            <div className="field">
              <label htmlFor="send-zone">Professor’s timezone</label>
              <select
                id="send-zone"
                value={zoneChoice}
                disabled={busy}
                onChange={(event) => setZoneChoice(event.target.value)}
              >
                <option value="">Choose the university’s timezone…</option>
                {timing.zone_options.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
              <p className="hint">
                This country has several timezones. Choose once per university to get a
                recommended send time; you can still send now.
              </p>
              <button type="button" className="button button-quiet" disabled={busy || !zoneChoice} onClick={saveZone}>
                Save timezone
              </button>
            </div>
          ) : null}
          {zone && advice.length > 0 ? (
            <p className="hint" data-testid="send-advice">
              Not ideal right now: {advice.join("; ")}. You can still send now.
            </p>
          ) : null}
          <div className="button-row">
            <button
              type="button"
              className="button"
              disabled={busy || locked || capped}
              onClick={() => send("now")}
            >
              {latest?.status === "unknown" ? "Send again…" : zone && advice.length > 0 ? "Send now" : "Send this email"}
            </button>
            {zone && advice.length > 0 && recommendedAt && latest?.status !== "unknown" ? (
              <button
                type="button"
                className="button button-quiet"
                disabled={busy || locked || capped}
                onClick={() => send("recommended")}
              >
                Send at {bothZones(recommendedAt, zone)}
              </button>
            ) : null}
          </div>
          <p className="hint">
            After you click Send you have 60 seconds to undo. Every check runs again just before it
            goes out.
          </p>
          {capped ? <p className="hint">You have reached today’s limit for your plan; try again tomorrow.</p> : null}
        </>
      ) : null}
    </section>
  );
}
