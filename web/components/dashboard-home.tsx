"use client";

// The dashboard home (Phase 12b, task.md §3.14). One request; every number is a
// count of stored rows, and every card says what to do next and links there.

import { useEffect, useState } from "react";

import { ApiError, getDashboard, type DashboardData } from "@/lib/api";
import { describeApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";

const REASONS: Readonly<Record<string, string>> = {
  too_new: "your first email was less than 14 days ago",
  too_few_sent: "fewer than 20 first emails have been sent",
  signals_missing: "reply tracking has not covered all recent emails",
  bounce_rate: "more than 5% of recent emails bounced",
  recent_stop: "a professor asked not to be contacted in the last 30 days",
  recent_stop_corrected: "a stop request in the last 30 days was relabelled",
  reply_unclear: "a recent reply could not be sorted with confidence",
};

function n(record: Readonly<Record<string, number>>, key: string): number {
  return record[key] ?? 0;
}

function Card({
  title,
  href,
  action,
  children,
}: {
  title: string;
  href: string;
  action: string;
  children: React.ReactNode;
}) {
  return (
    <li className="card" aria-label={title}>
      <div className="card-head">
        <h2>{title}</h2>
      </div>
      {children}
      <a href={href}>{action}</a>
    </li>
  );
}

type State = "loading" | "ready" | "signed-out" | "failed";

export function DashboardHome() {
  const [state, setState] = useState<State>("loading");
  const [data, setData] = useState<DashboardData | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    getDashboard()
      .then((result) => {
        if (!cancelled) {
          setData(result);
          setState("ready");
        }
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
  }, []);

  if (state === "loading") {
    return <p role="status">Loading your dashboard…</p>;
  }
  if (state === "signed-out") {
    return (
      <p className="alert">
        <a href="/login">Sign in</a> to see your dashboard.
      </p>
    );
  }
  if (state === "failed" || !data) {
    return (
      <p className="alert" role="alert">
        {error}
      </p>
    );
  }
  const r = data.replies;
  const s = data.sends;
  const positive = n(r, "positive") + n(r, "meeting") + n(r, "documents");
  const closed = n(r, "rejection") + n(r, "stop");
  const problems = n(s, "failed") + n(s, "unknown") + n(s, "bounced");
  if (!data.has_profile) {
    return (
      <ul className="grid" role="list">
        <Card title="Start with your profile" href="/onboarding" action="Start with your profile">
          <p>
            Your profile is the first step: matches, CV suggestions and drafts all use the facts you
            confirm there. Everything else on this page fills in as you go.
          </p>
        </Card>
        <Card title="Notifications" href="/notifications" action="Open notifications">
          <p>{data.notifications_unread ? `${data.notifications_unread} unread.` : "Nothing new."}</p>
        </Card>
      </ul>
    );
  }
  return (
    <ul className="grid" role="list">
      <Card
        title="Profile"
        href="/onboarding"
        action={data.profile_missing.length ? "Complete your profile" : "Review your profile"}
      >
        <p>
          {data.profile_percent}% complete
          {data.profile_missing.length ? `; missing: ${data.profile_missing.join(", ")}` : ""}.
        </p>
        <p>
          {n(data.facts, "pending")} facts to confirm, {n(data.facts, "confirmed")} confirmed.
        </p>
      </Card>
      <Card title="Documents and CV" href="/cv" action="Open your CV">
        <p>
          {n(data.documents, "parsed")} documents read
          {n(data.documents, "failed") ? `, ${n(data.documents, "failed")} could not be read` : ""}.
        </p>
        <p>
          {data.cv_versions} CV versions, {data.cv_approved} approved; {data.cv_suggestions_pending}{" "}
          suggestions waiting.
        </p>
      </Card>
      <Card title="Shortlist and deadlines" href="/matches" action="Open your matches">
        <p>
          {n(data.shortlist, "faculty")} professors and {n(data.shortlist, "program")} programs shortlisted.
        </p>
        {data.deadlines.length ? (
          <ul>
            {data.deadlines.map((d) => (
              <li key={d.program_id}>
                {d.name}: closes {formatDate(d.closing_date)} ({d.status}
                {d.last_checked_at ? `, checked ${formatDate(d.last_checked_at)}` : ", not yet checked"})
                {d.official_url ? (
                  <>
                    {" "}
                    <a href={d.official_url} rel="noopener noreferrer" target="_blank">
                      source
                    </a>
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        ) : (
          <p>No upcoming deadlines on your shortlist.</p>
        )}
      </Card>
      <Card title="Drafts and sending" href="/drafts" action="Open your drafts">
        <p>
          {n(data.drafts, "total")} drafts, {n(data.drafts, "approved")} approved.
        </p>
        <p>
          {n(s, "queued")} scheduled, {n(s, "sent")} sent, {n(s, "failed")} failed, {n(s, "bounced")} bounced (any email)
          {n(s, "unknown") ? `, ${n(s, "unknown")} unknown (check your Gmail Sent folder)` : ""}.
        </p>
        {problems ? <p className="alert">Some emails need your attention.</p> : null}
      </Card>
      <Card title="Replies" href="/replies" action="Open your replies">
        <p>
          {positive} interested, meeting or document requests; {n(r, "needs_review")} to check.
        </p>
        <p>
          {n(r, "neutral")} neutral, {closed} closed (rejections and stop requests).
        </p>
      </Card>
      <Card title="Follow-ups" href="/drafts" action="Review follow-ups">
        <p>
          {data.follow_ups_pending
            ? `${data.follow_ups_pending} follow-up${data.follow_ups_pending === 1 ? "" : "s"} waiting for your approval.`
            : "No follow-ups waiting."}
        </p>
      </Card>
      <Card title="Gmail and plan" href="/accounts" action="Manage accounts">
        <p>
          {n(data.accounts, "connected")} connected, {n(data.accounts, "reply_tracking")} with reply tracking
          {n(data.accounts, "needs_reauth") ? `, ${n(data.accounts, "needs_reauth")} need reconnecting` : ""}.
        </p>
        <p>
          Plan: {data.plan}, up to {data.daily_cap} emails a day.
          {data.plan === "free" && data.health_reasons.length
            ? ` Not yet eligible for more because ${data.health_reasons.map((x) => REASONS[x] ?? x).join("; ")}.`
            : ""}
        </p>
      </Card>
      <Card title="Notifications" href="/notifications" action="Open notifications">
        <p>{data.notifications_unread ? `${data.notifications_unread} unread.` : "Nothing new."}</p>
      </Card>
    </ul>
  );
}
