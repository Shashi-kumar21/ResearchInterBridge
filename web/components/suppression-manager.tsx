"use client";

// The student's do-not-contact list (Phase 10i/10j, task.md §14.3). Every value
// is rendered as React text. Only the student's own manual opt-outs can be
// removed; entries from professors' replies are permanent, and global entries
// (bounces, stop requests) are enforced without being listed.

import { useEffect, useState, type FormEvent } from "react";

import {
  addSuppression,
  ApiError,
  listSuppressions,
  removeSuppression,
  type SuppressionEntry,
} from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";

const REASONS: Readonly<Record<SuppressionEntry["reason"], string>> = {
  opt_out: "You added it",
  rejection: "The professor declined",
  not_interested: "The professor was not interested",
  stop: "The professor asked you to stop",
};

export function SuppressionManager() {
  const [entries, setEntries] = useState<readonly SuppressionEntry[] | null>(null);
  const [address, setAddress] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    listSuppressions()
      .then((list) => {
        if (!cancelled) {
          setEntries(list.entries);
        }
      })
      .catch((failure: unknown) => {
        if (!cancelled && !(failure instanceof ApiError && failure.status === 401)) {
          setError(describeApiError(failure));
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function add(event: FormEvent): void {
    event.preventDefault();
    const value = address.trim();
    if (!value) {
      return;
    }
    if (
      !window.confirm(
        `Never email ${value} again from your account? Drafts to this address will be blocked. You can undo this later because you added it yourself.`,
      )
    ) {
      return;
    }
    setBusy(true);
    setError(null);
    addSuppression(value)
      .then((entry) => {
        setEntries((current) => [...(current ?? []).filter((item) => item.address !== entry.address), entry]);
        setAddress("");
        setNotice(`${entry.address} is on your do-not-contact list.`);
      })
      .catch((failure: unknown) => setError(describeApiError(failure)))
      .finally(() => setBusy(false));
  }

  function remove(entry: SuppressionEntry): void {
    if (!window.confirm(`Allow emails to ${entry.address} again?`)) {
      return;
    }
    setBusy(true);
    setError(null);
    removeSuppression(entry.address)
      .then((list) => {
        setEntries(list.entries);
        setNotice(`${entry.address} was removed from your list.`);
      })
      .catch((failure: unknown) => setError(describeApiError(failure)))
      .finally(() => setBusy(false));
  }

  if (entries === null && !error) {
    return null;
  }

  return (
    <section aria-labelledby="suppression-title" className="research-browser">
      <h2 id="suppression-title">Do-not-contact list</h2>
      <p className="hint">
        Addresses here are never emailed from your account. Bounced addresses and professors who asked
        everyone to stop are blocked automatically for all students.
      </p>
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
      {entries && entries.length > 0 ? (
        <ul className="research-list" role="list">
          {entries.map((entry) => (
            <li key={entry.address} className="card">
              <div className="card-head">
                <h3>{entry.address}</h3>
                <span className="badge badge-planned">{REASONS[entry.reason]}</span>
              </div>
              <p className="hint">Added {formatDate(entry.created_at)}.</p>
              {entry.reason === "opt_out" ? (
                <button
                  type="button"
                  className="button button-quiet"
                  disabled={busy}
                  aria-label={`Remove ${entry.address} from the do-not-contact list`}
                  onClick={() => remove(entry)}
                >
                  Remove
                </button>
              ) : (
                <p className="hint">This came from the professor’s reply and is permanent.</p>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <p className="hint">Your list is empty.</p>
      )}
      <form onSubmit={add} className="field">
        <label htmlFor="suppression-address">Add an address</label>
        <input
          id="suppression-address"
          type="email"
          value={address}
          maxLength={254}
          autoComplete="off"
          onChange={(event) => setAddress(event.target.value)}
        />
        <button type="submit" className="button" disabled={busy || !address.trim()}>
          Never email this address
        </button>
      </form>
    </section>
  );
}
