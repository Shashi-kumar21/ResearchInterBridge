// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RepliesList } from "./replies-list";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function item(id: number, cls: string, overrides: Record<string, unknown> = {}) {
  return {
    id,
    draft_id: 5,
    professor: `Prof ${id}`,
    reply_class: cls,
    confidence: 0.8,
    why: ["happy to"],
    bounce_status: null,
    return_date: null,
    received_at: "2026-12-14T10:00:00Z",
    reviewed: false,
    answerable: ["positive", "meeting", "documents"].includes(cls),
    ...overrides,
  };
}

function serve(items: ReturnType<typeof item>[]) {
  const calls: { url: string; method: string; body: unknown }[] = [];
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, method, body });
    if (url.endsWith("/api/replies")) {
      return Promise.resolve(json({ replies: items, new_count: 0 }));
    }
    const id = Number(url.match(/replies\/(\d+)/)?.[1]);
    const target = items.find((x) => x.id === id)!;
    if (method === "PUT") {
      return Promise.resolve(json({ ...target, reply_class: body.reply_class, reviewed: true, why: [] }));
    }
    if (url.endsWith("/response")) {
      return Promise.resolve(json({ draft_id: 5, replaced_unapproved: id === 3 }));
    }
    if (url.endsWith("/reviewed")) {
      return Promise.resolve(json({ ...target, reviewed: true }));
    }
    return Promise.resolve(json({ error: { code: "not_found", message: "x" } }, 404));
  });
  return calls;
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("RepliesList", () => {
  it("puts interested and meeting replies first, with the reason and no email text", async () => {
    serve([
      item(1, "neutral", { why: ["thank you for your email"] }),
      item(2, "meeting", { why: ["schedule a call"] }),
      item(3, "bounce", { why: [], bounce_status: "5.1.1", answerable: false }),
      item(4, "needs_review", { why: [] }),
    ]);
    render(<RepliesList />);

    const headings = (await screen.findAllByRole("heading", { level: 2 })).map((h) => h.textContent);
    expect(headings[0]).toBe("Interested and meeting requests (1)");
    expect(headings).toEqual([
      "Interested and meeting requests (1)",
      "Needs your review (1)",
      "Acknowledged (1)",
      "Not delivered (1)",
    ]);
    const meeting = screen.getByRole("listitem", { name: "Reply from Prof 2" });
    expect(within(meeting).getByText(/Because it said: “schedule a call”/)).toBeVisible();
    expect(within(meeting).getByText("Meeting request · new")).toBeVisible();
    expect(screen.getByTestId("replies-new")).toHaveTextContent("2 new replies need your attention.");
    expect(within(screen.getByRole("listitem", { name: "Reply from Prof 3" })).getByText(/Delivery report, status 5.1.1./)).toBeVisible();
    expect(within(screen.getByRole("listitem", { name: "Reply from Prof 3" })).queryByLabelText("Type")).toBeNull();
    expect(within(screen.getByRole("listitem", { name: "Reply from Prof 4" })).getByText(/Read it in Gmail and choose the type/)).toBeVisible();
  });

  it("prepares a response draft for approval, never sending it", async () => {
    const calls = serve([item(2, "positive")]);
    const user = userEvent.setup();
    render(<RepliesList />);

    await user.click(await screen.findByRole("button", { name: "Write a response to Prof 2" }));

    expect(await screen.findByText(/nothing is sent automatically/)).toBeVisible();
    expect(screen.getByRole("link", { name: /review and approve it/ })).toHaveAttribute("href", "/drafts?draft=5");
    expect(calls.some((c) => c.url.endsWith("/send"))).toBe(false);
  });

  it("says when a response sets aside unapproved edits, and refreshes the badge", async () => {
    serve([item(3, "positive")]);
    const changed = vi.fn();
    window.addEventListener("rib:replies-changed", changed);
    const user = userEvent.setup();
    render(<RepliesList />);

    await user.click(await screen.findByRole("button", { name: "Write a response to Prof 3" }));

    expect(await screen.findByText(/unapproved response to an earlier reply was set aside/)).toBeVisible();
    expect(changed).toHaveBeenCalledTimes(1);
    window.removeEventListener("rib:replies-changed", changed);
  });

  it("changes a type and says when that blocks the professor", async () => {
    const calls = serve([item(4, "needs_review", { why: [] })]);
    const user = userEvent.setup();
    render(<RepliesList />);

    await user.selectOptions(await screen.findByLabelText("Type"), "stop");

    expect(await screen.findByText("Prof 4 will not be emailed again from your account.")).toBeVisible();
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ reply_class: "stop" });
  });

  it("shows an out-of-office return date and explains reply tracking when empty", async () => {
    serve([item(6, "out_of_office", { return_date: "2027-01-20", answerable: false })]);
    render(<RepliesList />);
    expect(await screen.findByText(/Back on 2027-01-20; your follow-up waits until then./)).toBeVisible();
    cleanup();

    serve([]);
    render(<RepliesList />);
    expect(await screen.findByText(/Turn on reply tracking/)).toBeVisible();
  });
});
