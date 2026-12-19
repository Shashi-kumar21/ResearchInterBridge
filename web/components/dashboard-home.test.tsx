// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DashboardHome } from "./dashboard-home";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

const DATA = {
  has_profile: true,
  profile_percent: 80,
  profile_missing: ["GPA"],
  facts: { pending: 2, confirmed: 5 },
  documents: { parsed: 1 },
  cv_versions: 2,
  cv_approved: 1,
  cv_suggestions_pending: 3,
  shortlist: { faculty: 4, program: 1 },
  deadlines: [
    {
      program_id: 9,
      name: "Summer Research",
      closing_date: "2027-01-31",
      status: "open",
      official_url: "https://uni.example/summer",
      last_checked_at: "2026-12-01T00:00:00Z",
    },
  ],
  drafts: { total: 6, approved: 2 },
  sends: { queued: 1, sent: 3, unknown: 1, bounced: 1 },
  replies: { positive: 1, meeting: 1, needs_review: 1, rejection: 1 },
  follow_ups_pending: 1,
  accounts: { connected: 1, needs_reauth: 0, reply_tracking: 1 },
  plan: "free",
  daily_cap: 20,
  health_reasons: ["too_few_sent"],
  notifications_unread: 2,
};

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("DashboardHome", () => {
  it("shows every workflow with a next action and sources for deadlines", async () => {
    fetchMock.mockResolvedValue(json(DATA));
    render(<DashboardHome />);

    const profile = await screen.findByRole("listitem", { name: "Profile" });
    expect(within(profile).getByText(/80% complete; missing: GPA/)).toBeVisible();
    expect(within(profile).getByRole("link", { name: "Complete your profile" })).toHaveAttribute(
      "href",
      "/onboarding",
    );
    const sending = screen.getByRole("listitem", { name: "Drafts and sending" });
    expect(within(sending).getByText(/1 unknown \(check your Gmail Sent folder\)/)).toBeVisible();
    expect(within(sending).getByText("Some emails need your attention.")).toBeVisible();
    expect(screen.getByRole("link", { name: "source" })).toHaveAttribute("href", "https://uni.example/summer");
    expect(screen.getByText(/2 interested, meeting or document requests; 1 to check/)).toBeVisible();
    expect(screen.getByText(/Not yet eligible for more because fewer than 20 first emails/)).toBeVisible();
    expect(screen.getByText("2 unread.")).toBeVisible();
  });

  it("starts a new student with the profile", async () => {
    fetchMock.mockResolvedValue(json({ ...DATA, has_profile: false, profile_percent: 0 }));
    render(<DashboardHome />);

    const first = await screen.findByRole("listitem", { name: "Start with your profile" });
    expect(within(first).getByRole("link", { name: "Start with your profile" })).toHaveAttribute(
      "href",
      "/onboarding",
    );
    expect(screen.queryByRole("listitem", { name: "Drafts and sending" })).toBeNull();
  });

  it("asks a signed-out visitor to sign in", async () => {
    fetchMock.mockResolvedValue(json({ error: { code: "unauthorized", message: "x" } }, 401));
    render(<DashboardHome />);
    expect(await screen.findByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login");
  });
});
