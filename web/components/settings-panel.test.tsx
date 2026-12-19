// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsPanel } from "./settings-panel";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("SettingsPanel", () => {
  it("only deletes once the password is given and DELETE is typed", async () => {
    fetchMock.mockResolvedValue(
      json({
        accounts: [
          { email: "a@gmail.com", result: "revoked" },
          { email: "b@gmail.com", result: "timeout" },
        ],
        send_in_flight: true,
        cancelled_sends: 2,
        google_permissions_url: "https://myaccount.google.com/connections",
      }),
    );
    const user = userEvent.setup();
    render(<SettingsPanel />);
    const submit = screen.getByRole("button", { name: "Delete my account" });

    expect(submit).toBeDisabled();
    await user.type(screen.getByLabelText("Your password"), "secret");
    await user.type(screen.getByLabelText("Type DELETE to confirm"), "delete");
    expect(submit).toBeDisabled();
    await user.clear(screen.getByLabelText("Type DELETE to confirm"));
    await user.type(screen.getByLabelText("Type DELETE to confirm"), "DELETE");
    await user.click(submit);

    expect(await screen.findByText("Your account is deleted")).toBeVisible();
    expect(screen.getByText(/a@gmail\.com: Access removed/)).toBeVisible();
    expect(screen.getByText(/b@gmail\.com: Google did not answer in time/)).toBeVisible();
    expect(screen.getByText(/may have gone out/)).toBeVisible();
    expect(screen.getByRole("link", { name: "Open your Google account permissions" })).toHaveAttribute(
      "href",
      "https://myaccount.google.com/connections",
    );
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.method).toBe("DELETE");
    expect(JSON.parse(String(init.body))).toEqual({ password: "secret", confirm: "DELETE" });
  });

  it("keeps the form and explains a wrong password", async () => {
    fetchMock.mockResolvedValue(
      json({ error: { code: "wrong_password", message: "password is incorrect; account was not deleted." } }, 403),
    );
    const user = userEvent.setup();
    render(<SettingsPanel />);
    await user.type(screen.getByLabelText("Your password"), "nope");
    await user.type(screen.getByLabelText("Type DELETE to confirm"), "DELETE");
    await user.click(screen.getByRole("button", { name: "Delete my account" }));

    expect(await screen.findByRole("alert")).toBeVisible();
    expect(screen.getByRole("button", { name: "Delete my account" })).toBeVisible();
  });
});
