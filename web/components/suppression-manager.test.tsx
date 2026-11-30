// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SuppressionManager } from "./suppression-manager";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

type Entry = { address: string; reason: string; created_at: string };

function serve(entries: Entry[]) {
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url.endsWith("/api/suppressions") && method === "GET") {
      return Promise.resolve(json({ entries }));
    }
    if (url.endsWith("/api/suppressions") && method === "POST") {
      const entry = { address: String(body.address).trim().toLowerCase(), reason: "opt_out", created_at: "2026-12-01T10:00:00Z" };
      entries.push(entry);
      return Promise.resolve(json(entry, 201));
    }
    if (url.endsWith("/api/suppressions/remove")) {
      entries = entries.filter((e) => e.address !== body.address);
      return Promise.resolve(json({ entries }));
    }
    return Promise.resolve(json({ error: { code: "not_found", message: "x" } }, 404));
  });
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

describe("SuppressionManager", () => {
  it("lists entries, removes only the student's own opt-outs, and escapes text", async () => {
    serve([
      { address: "mine@example.org", reason: "opt_out", created_at: "2026-11-30T10:00:00Z" },
      { address: "<b>x</b>@example.org", reason: "not_interested", created_at: "2026-11-30T10:00:00Z" },
    ]);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    const { container } = render(<SuppressionManager />);

    expect(await screen.findByRole("heading", { name: "mine@example.org" })).toBeVisible();
    expect(screen.getByRole("heading", { name: "<b>x</b>@example.org" })).toBeVisible();
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByText("This came from the professor’s reply and is permanent.")).toBeVisible();
    expect(screen.getAllByRole("button", { name: /Remove/ })).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Remove mine@example.org from the do-not-contact list" }));

    expect(confirm).toHaveBeenCalledWith("Allow emails to mine@example.org again?");
    await waitFor(() => expect(screen.queryByRole("heading", { name: "mine@example.org" })).toBeNull());
  });

  it("asks before adding an address and does nothing when cancelled", async () => {
    serve([]);
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const user = userEvent.setup();
    render(<SuppressionManager />);
    await user.type(await screen.findByLabelText("Add an address"), "Prof@Example.org");

    await user.click(screen.getByRole("button", { name: "Never email this address" }));
    expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit)?.method === "POST")).toBe(false);

    await user.click(screen.getByRole("button", { name: "Never email this address" }));
    expect(confirm.mock.calls[1]?.[0]).toMatch(/Never email Prof@Example.org again/);
    expect(await screen.findByText("prof@example.org is on your do-not-contact list.")).toBeVisible();
    expect(screen.getByRole("heading", { name: "prof@example.org" })).toBeVisible();
  });
});
