// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fixFor } from "@/lib/send-copy";
import type { SendRecord } from "@/lib/api";

import { ActivityList } from "./activity-list";
import { hrefFor } from "./notifications-list";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function event(id: number, action: string) {
  return { id, action, outcome: "success", occurred_at: "2026-12-19T10:00:00Z", target_type: null, target_id: null };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("ActivityList", () => {
  it("says what happened in plain words and loads earlier pages", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      return Promise.resolve(
        url.includes("before=")
          ? json({ events: [event(1, "account.registered")], next_before: null })
          : json({ events: [event(3, "draft.approved"), event(2, "plan.demoted")], next_before: 2 }),
      );
    });
    const user = userEvent.setup();
    render(<ActivityList />);

    expect(await screen.findByText(/You approved a draft\./)).toBeVisible();
    expect(screen.getByText(/Your sending plan was lowered\./)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Show earlier activity" }));
    expect(await screen.findByText(/You created your account\./)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Show earlier activity" })).toBeNull();
    expect(fetchMock.mock.calls.some((c) => String(c[0]).endsWith("/api/activity?before=2"))).toBe(true);
  });
});

describe("actionable errors", () => {
  function send(status: string, error_code: string | null): SendRecord {
    return { status, error_code } as unknown as SendRecord;
  }

  it("links each fixable problem to where it is fixed", () => {
    expect(fixFor(send("paused", "send_reauth_needed"))?.href).toBe("/accounts");
    expect(fixFor(send("cancelled", "sender_name_missing"))?.href).toBe("/onboarding");
    expect(fixFor(send("unknown", null))?.href).toContain("mail.google.com");
    expect(fixFor(send("cancelled", "draft_changed"))).toBeNull();
    expect(fixFor(send("sent", null))).toBeNull();
  });

  it("opens the draft from a send notification", () => {
    const base = {
      id: 1,
      target_type: "email_send",
      target_id: 4,
      created_at: "2026-12-19T10:00:00Z",
      read_at: null,
      available: true,
    };
    expect(hrefFor({ ...base, kind: "send_cancelled", draft_id: 7 })).toBe("/drafts?draft=7");
    expect(hrefFor({ ...base, kind: "send_failed", draft_id: null })).toBe("/drafts");
  });
});
