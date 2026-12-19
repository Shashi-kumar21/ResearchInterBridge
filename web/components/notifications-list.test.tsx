// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NotificationBell } from "./notification-bell";
import { NotificationsList, hrefFor } from "./notifications-list";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function note(id: number, kind: string, overrides: Record<string, unknown> = {}) {
  return {
    id,
    kind,
    target_type: "email_reply",
    target_id: 10 + id,
    created_at: "2026-12-19T10:00:00Z",
    read_at: null,
    available: true,
    ...overrides,
  };
}

function serve(items: ReturnType<typeof note>[]) {
  const calls: { url: string; method: string }[] = [];
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({ url, method });
    if (url.endsWith("/api/notifications")) {
      return Promise.resolve(json({ notifications: items, unread: items.filter((i) => !i.read_at).length }));
    }
    if (url.endsWith("/count")) {
      return Promise.resolve(json({ unread: 3 }));
    }
    if (url.endsWith("/read-all")) {
      return Promise.resolve(json({ unread: 0 }));
    }
    return Promise.resolve(new Response(null, { status: 204 }));
  });
  return calls;
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  fetchMock.mockReset();
});

describe("NotificationsList", () => {
  it("says what happened, links to act, and marks a gone target", async () => {
    serve([
      note(1, "reply_answerable"),
      note(2, "follow_up_ready", { target_type: "email_draft", target_id: 7 }),
      note(3, "reply_needs_review", { available: false }),
    ]);
    render(<NotificationsList />);

    expect(await screen.findByText(/replied with interest/)).toBeVisible();
    const links = screen.getAllByRole("link", { name: "Open" });
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["/replies", "/drafts?draft=7"]);
    expect(screen.getByText("No longer available.")).toBeVisible();
    expect(screen.getByText(/we do not send emails or push messages/)).toBeVisible();
  });

  it("marks all as read and tells the bell to refresh", async () => {
    const calls = serve([note(1, "send_failed", { target_type: "email_send" })]);
    const changed = vi.fn();
    window.addEventListener("rib:notifications-changed", changed);
    const user = userEvent.setup();
    render(<NotificationsList />);

    await user.click(await screen.findByRole("button", { name: "Mark all as read" }));

    expect(calls.some((c) => c.url.endsWith("/read-all") && c.method === "POST")).toBe(true);
    expect(changed).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("New")).toBeNull();
    window.removeEventListener("rib:notifications-changed", changed);
  });

  it("routes each kind", () => {
    expect(hrefFor(note(1, "account_needs_reauth") as never)).toBe("/accounts");
    expect(hrefFor(note(1, "send_unknown") as never)).toBe("/drafts");
    expect(hrefFor(note(1, "plan_changed", { available: false }) as never)).toBeNull();
  });
});

describe("NotificationBell", () => {
  it("shows the unread count and refetches on a change, without polling", async () => {
    const calls = serve([]);
    render(<NotificationBell />);

    expect(await screen.findByRole("link", { name: "Notifications, 3 unread" })).toHaveAttribute(
      "href",
      "/notifications",
    );
    window.dispatchEvent(new Event("rib:replies-changed"));
    await vi.waitFor(() => expect(calls.filter((c) => c.url.endsWith("/count"))).toHaveLength(2));
  });
});
