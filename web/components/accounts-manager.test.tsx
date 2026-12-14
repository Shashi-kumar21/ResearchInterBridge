// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountsManager } from "./accounts-manager";

const fetchMock = vi.fn();

const ACCOUNT = {
  id: 3,
  provider: "gmail",
  email: "asha.rao@gmail.com",
  display_name: "Asha Rao",
  scopes: ["openid", "https://www.googleapis.com/auth/gmail.send"],
  connected_at: "2026-11-29T10:00:00Z",
  needs_reauth: false,
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function listing(accounts: unknown[], enabled = true) {
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url.endsWith("/api/email-accounts") && method === "GET") {
      return Promise.resolve(json({ accounts, enabled }));
    }
    if (url.endsWith("/google/start")) {
      return Promise.resolve(
        json({ authorization_url: "https://accounts.google.com/o/oauth2/v2/auth?state=abc" }),
      );
    }
    if (method === "DELETE") {
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    return Promise.resolve(json({ error: { code: "not_found", message: "no route" } }, 404));
  });
}

const assign = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  assign.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  window.history.replaceState(null, "", "/accounts");
  Object.defineProperty(window, "location", {
    configurable: true,
    value: { ...window.location, href: window.location.href, assign },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("AccountsManager", () => {
  it("lists accounts with a Send only label and no token or raw scope", async () => {
    listing([ACCOUNT]);
    const { container } = render(<AccountsManager />);

    expect(await screen.findByRole("heading", { name: "asha.rao@gmail.com" })).toBeVisible();
    expect(screen.getByText("Send only")).toBeVisible();
    expect(screen.getByText(/Shown to professors as “Asha Rao”/)).toBeVisible();
    expect(container.textContent).not.toMatch(/googleapis|token|refresh/i);
    expect(screen.getByRole("button", { name: "Connect another Gmail account" })).toBeEnabled();
  });

  it("connects through a full-page navigation to Google only", async () => {
    listing([]);
    const user = userEvent.setup();
    render(<AccountsManager />);

    await user.click(await screen.findByRole("button", { name: "Connect a Gmail account" }));

    await waitFor(() =>
      expect(assign).toHaveBeenCalledWith("https://accounts.google.com/o/oauth2/v2/auth?state=abc"),
    );
  });

  it("refuses to open a sign-in address that is not Google's", async () => {
    listing([]);
    fetchMock.mockImplementation((input: RequestInfo | URL) =>
      Promise.resolve(
        String(input).endsWith("/google/start")
          ? json({ authorization_url: "https://evil.example/auth" })
          : json({ accounts: [], enabled: true }),
      ),
    );
    const user = userEvent.setup();
    render(<AccountsManager />);

    await user.click(await screen.findByRole("button", { name: "Connect a Gmail account" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("unexpected sign-in address");
    expect(assign).not.toHaveBeenCalled();
  });

  it.each([
    ["?gmail=connected", "status", "Gmail account connected"],
    ["?gmail_error=oauth_denied", "alert", "Google sign-in was cancelled"],
    ["?gmail_error=session_expired", "alert", "Your session expired"],
    ["?gmail_error=rate_limited", "alert", "Too many connection attempts"],
    ["?gmail_error=something_new", "alert", "Google sign-in did not finish"],
  ])("shows the callback result %s and removes it from the URL", async (query, role, text) => {
    window.history.replaceState(null, "", `/accounts${query}`);
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...window.location, href: `http://localhost:3000/accounts${query}`, assign },
    });
    const replace = vi.spyOn(window.history, "replaceState");
    listing([ACCOUNT]);
    render(<AccountsManager />);

    expect(await screen.findByRole(role)).toHaveTextContent(text);
    expect(replace).toHaveBeenCalledWith(null, "", "/accounts");
  });

  it("confirms a disconnect and explains that approvals are cleared", async () => {
    listing([ACCOUNT]);
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const user = userEvent.setup();
    render(<AccountsManager />);
    const button = await screen.findByRole("button", { name: "Disconnect asha.rao@gmail.com" });

    await user.click(button);
    expect(confirm.mock.calls[0]?.[0]).toMatch(/revoked at Google.*approval on them is cleared/);
    expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit)?.method === "DELETE")).toBe(false);

    await user.click(button);
    expect(await screen.findByText(/disconnected and its access revoked/)).toBeVisible();
    expect(screen.queryByRole("heading", { name: "asha.rao@gmail.com" })).toBeNull();
    const deleted = fetchMock.mock.calls.find(([, init]) => (init as RequestInit)?.method === "DELETE");
    expect(String(deleted?.[0])).toMatch(/\/api\/email-accounts\/3$/);
  });

  it("explains when Gmail is off on this server and hides Connect", async () => {
    listing([], false);
    render(<AccountsManager />);

    expect(await screen.findByText(/Gmail is turned off on this server/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Connect/ })).toBeNull();
  });

  it("asks a signed-out visitor to sign in", async () => {
    fetchMock.mockResolvedValue(json({ error: { code: "invalid_session", message: "x" } }, 401));
    render(<AccountsManager />);

    expect(await screen.findByRole("link", { name: /sign in/i })).toBeVisible();
  });

  it("flags an account Google stopped accepting and offers Reconnect", async () => {
    listing([{ ...ACCOUNT, needs_reauth: true }]);
    const user = userEvent.setup();
    render(<AccountsManager />);

    expect(await screen.findByText("Reconnect needed")).toBeVisible();
    expect(screen.queryByText("Send only")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Reconnect asha.rao@gmail.com" }));
    await waitFor(() => expect(assign).toHaveBeenCalled());
  });

  it("explains that a Gmail account can belong to one student only", async () => {
    window.history.replaceState(null, "", "/accounts?gmail_error=email_account_taken");
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...window.location, href: "http://localhost:3000/accounts?gmail_error=email_account_taken", assign },
    });
    listing([]);
    render(<AccountsManager />);

    expect(await screen.findByRole("alert")).toHaveTextContent("can belong to one student only");
  });

  it("shows the warm-up step and resumes all paused emails from an account", async () => {
    listing([{ ...ACCOUNT, warmup_day: 2, daily_ceiling: 7, sent_last_24h: 3, paused_sends: 2 }]);
    const base = fetchMock.getMockImplementation();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/resume") ? Promise.resolve(json({ resumed: 2 })) : base!(input, init),
    );
    const user = userEvent.setup();
    render(<AccountsManager />);

    expect(await screen.findByTestId("usage-3")).toHaveTextContent(
      "Warming up: day 2 of 7, so up to 7 emails a day from this account for now.",
    );
    expect(screen.getByTestId("usage-3")).toHaveTextContent("Sent in the last 24 hours: 3.");
    expect(screen.getByText(/2 emails are paused because of this account/)).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Resume all paused emails from asha.rao@gmail.com" }));

    expect(await screen.findByText(/2 paused emails are queued again/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Resume all/ })).toBeNull();
  });

  it("does not offer resume all until the account is reconnected", async () => {
    listing([{ ...ACCOUNT, needs_reauth: true, warmup_day: null, daily_ceiling: 20, sent_last_24h: 0, paused_sends: 1 }]);
    render(<AccountsManager />);

    expect(await screen.findByText(/1 email is paused because of this account. Reconnect it, then resume./)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Resume all/ })).toBeNull();
    expect(screen.getByTestId("usage-3")).toHaveTextContent("Fully warmed up: up to 20 emails a day");
  });

  it("explains reply tracking and asks Google once for read access", async () => {
    listing([{ ...ACCOUNT, reply_tracking: false, read_permission: false }]);
    const base = fetchMock.getMockImplementation();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/reply-tracking") && init?.method === "POST"
        ? Promise.resolve(json({ enabled: false, authorization_url: "https://accounts.google.com/o/oauth2/v2/auth?scope=read" }))
        : base!(input, init),
    );
    const user = userEvent.setup();
    render(<AccountsManager />);

    const panel = await screen.findByTestId("tracking-3");
    expect(panel).toHaveTextContent("Reply tracking is off.");
    expect(panel).toHaveTextContent("never the email text");
    expect(screen.queryByRole("button", { name: /Remove read permission/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Turn on reply tracking for asha.rao@gmail.com" }));

    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://accounts.google.com/o/oauth2/v2/auth?scope=read"));
  });

  it("turns tracking off without disconnecting, and removing read permission is a confirmed disconnect", async () => {
    listing([{ ...ACCOUNT, reply_tracking: true, read_permission: true }]);
    const base = fetchMock.getMockImplementation();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/reply-tracking") && init?.method === "DELETE"
        ? Promise.resolve(json({ ...ACCOUNT, reply_tracking: false, read_permission: true }))
        : base!(input, init),
    );
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false);
    const user = userEvent.setup();
    render(<AccountsManager />);

    await user.click(await screen.findByRole("button", { name: "Turn off reply tracking for asha.rao@gmail.com" }));
    expect(await screen.findByText(/Nothing more will be read; sending still works./)).toBeVisible();
    expect(screen.getByTestId("tracking-3")).toHaveTextContent("Reply tracking is off.");

    await user.click(screen.getByRole("button", { name: "Remove read permission for asha.rao@gmail.com" }));
    expect(confirm.mock.calls[0]?.[0]).toMatch(/only remove read access together with send access/);
    expect(fetchMock.mock.calls.some(([url, init]) => String(url).match(/email-accounts\/3$/) && (init as RequestInit)?.method === "DELETE")).toBe(false);
  });

  it("shows the reply-tracking callback result", async () => {
    window.history.replaceState(null, "", "/accounts?gmail=tracking_on");
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...window.location, href: "http://localhost:3000/accounts?gmail=tracking_on", assign },
    });
    listing([ACCOUNT]);
    render(<AccountsManager />);

    expect(await screen.findByRole("status")).toHaveTextContent("Reply tracking is on.");
  });
});

