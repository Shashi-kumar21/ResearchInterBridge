// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DraftStudio } from "./draft-studio";

const fetchMock = vi.fn();

const TARGET = {
  id: 1,
  target_type: "faculty",
  target_id: 11,
  target_name: "Jane Doe",
  status: "shortlisted",
  snapshot: null,
  current: null,
  created_at: "2026-11-20T10:00:00Z",
  updated_at: "2026-11-20T10:00:00Z",
};

function version(no: number, overrides: Record<string, unknown> = {}) {
  return {
    version_no: no,
    source: no === 1 ? "generated" : "edited",
    subject: "Research internship inquiry: Protein Folding",
    body: "Dear Professor Jane Doe,\n\nYour paper caught my interest.",
    recipient: "jane.doe@cs.example.edu",
    cv_version_id: 7,
    sender_account_id: null,
    sender_email: null,
    evidence: [{ claim: "Paper: Protein Folding", source: "https://doi.org/10.1234/pf" }],
    flags: [],
    created_at: "2026-11-28T10:00:00Z",
    ...overrides,
  };
}

function draft(overrides: Record<string, unknown> = {}) {
  const current = (overrides.current as ReturnType<typeof version>) ?? version(1);
  return {
    id: 5,
    target_type: "faculty",
    target_id: 11,
    target_name: "Jane Doe",
    current,
    history: [current],
    lint: [] as { code: string; level: string; message: string }[],
    approval: null as { version_no: number; content_sha256: string; approved_at: string } | null,
    created_at: "2026-11-28T10:00:00Z",
    updated_at: "2026-11-28T10:00:00Z",
    ...overrides,
  };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function calls(): { url: string; method: string; body: unknown }[] {
  return fetchMock.mock.calls.map(([input, init]) => ({
    url: String(input),
    method: (init as RequestInit | undefined)?.method ?? "GET",
    body: (init as RequestInit | undefined)?.body ? JSON.parse(String((init as RequestInit).body)) : undefined,
  }));
}

interface State {
  drafts: unknown[];
  shortlist: unknown[];
  cv: unknown[];
  current: ReturnType<typeof draft>;
  onApprove?: () => Response;
  onSave?: (body: { subject: string; body: string }) => Response;
  accounts?: unknown[];
  gmail?: boolean;
  accountsFail?: boolean;
}

function router(state: State) {
  return (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url.endsWith("/api/drafts") && method === "GET") {
      return Promise.resolve(json({ drafts: state.drafts }));
    }
    if (url.includes("/api/shortlist")) {
      return Promise.resolve(json({ items: state.shortlist }));
    }
    if (url.endsWith("/api/cv/versions")) {
      return Promise.resolve(json({ versions: state.cv }));
    }
    if (url.endsWith("/api/email-accounts")) {
      if (state.accountsFail) {
        return Promise.resolve(json({ error: { code: "internal_error", message: "x" } }, 500));
      }
      return Promise.resolve(json({ accounts: state.accounts ?? [], enabled: state.gmail ?? false }));
    }
    if (url.endsWith("/sender") && method === "PUT") {
      const accounts = (state.accounts ?? []) as { id: number; email: string }[];
      const chosen = accounts.find((item) => item.id === body.account_id);
      const next = version(state.current.current.version_no + 1, {
        subject: state.current.current.subject,
        body: state.current.current.body,
        sender_account_id: chosen ? chosen.id : null,
        sender_email: chosen ? chosen.email : null,
      });
      state.current = { ...state.current, current: next, history: [next, ...state.current.history], approval: null };
      return Promise.resolve(json(state.current));
    }
    if (url.endsWith("/api/drafts") && method === "POST") {
      return Promise.resolve(json(state.current));
    }
    if (url.endsWith("/approve")) {
      if (state.onApprove) {
        return Promise.resolve(state.onApprove());
      }
      state.current = { ...state.current, approval: { version_no: state.current.current.version_no, content_sha256: "x", approved_at: "2026-11-28T11:00:00Z" } };
      return Promise.resolve(json(state.current));
    }
    if (url.endsWith("/approval") && method === "DELETE") {
      state.current = { ...state.current, approval: null };
      return Promise.resolve(json(state.current));
    }
    if (/\/api\/drafts\/\d+$/.test(url) && method === "PUT") {
      if (state.onSave) {
        return Promise.resolve(state.onSave(body));
      }
      const next = version(state.current.current.version_no + 1, { subject: body.subject, body: body.body });
      state.current = { ...state.current, current: next, history: [next, ...state.current.history], approval: null };
      return Promise.resolve(json(state.current));
    }
    if (/\/api\/drafts\/\d+$/.test(url)) {
      return Promise.resolve(json(state.current));
    }
    return Promise.resolve(json({ error: { code: "not_found", message: "no route" } }, 404));
  };
}

function ready(overrides: Partial<State> = {}): State {
  return { drafts: [], shortlist: [TARGET], cv: [{ id: 7 }], current: draft(), ...overrides };
}

async function openJane(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: /draft for Jane Doe/ }));
  await screen.findByRole("heading", { name: "Email to Jane Doe" });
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

describe("DraftStudio", () => {
  it("asks for sign-in without a session", async () => {
    fetchMock.mockImplementation(() =>
      Promise.resolve(json({ error: { code: "invalid_session", message: "no" } }, 401)),
    );
    render(<DraftStudio />);

    expect(await screen.findByRole("heading", { name: "You are not signed in" })).toBeVisible();
  });

  it("explains an empty shortlist and a missing CV", async () => {
    fetchMock.mockImplementation(router(ready({ shortlist: [], cv: [] })));
    render(<DraftStudio />);

    expect(await screen.findByRole("link", { name: "Shortlist a professor" })).toHaveAttribute("href", "/matches");
    expect(screen.getByRole("link", { name: "Prepare your CV" })).toHaveAttribute("href", "/cv");
  });

  it("creates a draft and renders HTML in the body as plain text", async () => {
    const hostile = draft({ current: version(1, { body: '<img src=x onerror="alert(1)"> Hello' }) });
    fetchMock.mockImplementation(router(ready({ current: hostile })));
    const user = userEvent.setup();
    render(<DraftStudio />);

    await openJane(user);

    expect(screen.getByLabelText("Message")).toHaveValue('<img src=x onerror="alert(1)"> Hello');
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByText("No issues found. This draft passes every deliverability check.")).toBeVisible();
    expect(calls().some((call) => call.method === "POST" && call.url.endsWith("/api/drafts"))).toBe(true);
  });

  it("shows blocking and warning checks inline and keeps approval disabled while blocked", async () => {
    const blocked = draft({
      lint: [
        { code: "spam_phrase", level: "block", message: "Remove wording that reads as spam: 'click here'." },
        { code: "exclamations", level: "warn", message: "Use fewer exclamation marks (2 found)." },
      ],
    });
    fetchMock.mockImplementation(router(ready({ current: blocked })));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);

    const checks = screen.getByRole("list", { name: "Deliverability checks" });
    expect(checks).toHaveTextContent("Must fix: Remove wording that reads as spam: 'click here'.");
    expect(checks).toHaveTextContent("Suggestion: Use fewer exclamation marks (2 found).");
    expect(screen.getByRole("button", { name: "Approve this exact version" })).toBeDisabled();
  });

  it("approves, then an edit clears the approval and says so", async () => {
    const state = ready();
    fetchMock.mockImplementation(router(state));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);

    await user.click(screen.getByRole("button", { name: "Approve this exact version" }));
    expect(await screen.findByText(/Approved version 1 on/)).toBeVisible();
    expect(calls().find((call) => call.url.endsWith("/approve"))?.body).toEqual({ version_no: 1 });

    await user.type(screen.getByLabelText("Message"), " Thanks.");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(await screen.findByText(/Your edit cleared the approval; review and approve again./)).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve this exact version" })).toBeEnabled();
  });

  it("reloads the draft when it changed elsewhere before approval", async () => {
    const state = ready();
    state.onApprove = () => {
      state.current = draft({ current: version(2, { body: "Changed elsewhere." }) });
      state.onApprove = undefined;
      return json({ error: { code: "draft_changed", message: "changed" } }, 409);
    };
    fetchMock.mockImplementation(router(state));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);

    await user.click(screen.getByRole("button", { name: "Approve this exact version" }));

    expect(await screen.findByText(/This draft changed since you reviewed it/)).toBeVisible();
    expect(screen.getByLabelText("Message")).toHaveValue("Changed elsewhere.");
  });

  it("withdraws an approval and shows the version history", async () => {
    const approved = draft({
      current: version(2),
      history: [version(2), version(1, { body: "First wording." })],
      approval: { version_no: 2, content_sha256: "x", approved_at: "2026-11-28T11:00:00Z" },
    });
    fetchMock.mockImplementation(router(ready({ current: approved, drafts: [{ id: 5, target_id: 11, target_name: "Jane Doe", subject: "s", version_no: 2, recipient: "jane.doe@cs.example.edu", flag_count: 0, approved: true, updated_at: "2026-11-28T11:00:00Z" }] })));
    const user = userEvent.setup();
    render(<DraftStudio />);

    expect(await screen.findByText("Approved")).toBeVisible();
    await openJane(user);
    await user.click(screen.getByText("Version history (2)"));
    await user.click(screen.getByRole("button", { name: "View version 1" }));
    expect(screen.getByText("First wording.")).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Withdraw approval" }));
    expect(await screen.findByText("Approval withdrawn.")).toBeVisible();
  });

  it("blocks approval and explains an unverified recipient", async () => {
    const noEmail = draft({ current: version(1, { recipient: null }) });
    fetchMock.mockImplementation(router(ready({ current: noEmail })));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);

    expect(screen.getByText(/To: no verified email yet/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve this exact version" })).toBeDisabled();
  });

  it("keeps unsaved changes by blocking another draft and never polls", async () => {
    fetchMock.mockImplementation(router(ready()));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);
    await user.type(screen.getByLabelText("Subject"), " now");

    expect(screen.getByRole("button", { name: /draft for Jane Doe/ })).toBeDisabled();
    expect(screen.getByText("Save or discard your changes before opening another draft.")).toBeVisible();
    const count = fetchMock.mock.calls.length;
    await new Promise((resolve) => setTimeout(resolve, 50));
    await waitFor(() => expect(fetchMock.mock.calls.length).toBe(count));
  });

  it("asks before Regenerate and does nothing when the student cancels", async () => {
    const approved = draft({ approval: { version_no: 1, content_sha256: "x", approved_at: "2026-11-28T11:00:00Z" } });
    fetchMock.mockImplementation(router(ready({ current: approved })));
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);
    const posts = () => calls().filter((call) => call.method === "POST" && call.url.endsWith("/api/drafts")).length;
    const before = posts();

    await user.click(screen.getByRole("button", { name: "Regenerate" }));
    expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining("clears your approval"));
    expect(posts()).toBe(before);

    await user.click(screen.getByRole("button", { name: "Regenerate" }));
    expect(await screen.findByText("Regenerated from verified facts as a new version.")).toBeVisible();
    expect(posts()).toBe(before + 1);
  });

  it("guards against leaving with unsaved changes", async () => {
    fetchMock.mockImplementation(router(ready()));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);

    const clean = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(clean);
    expect(clean.defaultPrevented).toBe(false);

    await user.type(screen.getByLabelText("Subject"), " edited");
    const dirty = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(dirty);
    expect(dirty.defaultPrevented).toBe(true);
  });

  it("loads an older version into the editor to save it as current", async () => {
    const withHistory = draft({
      current: version(2),
      history: [version(2), version(1, { subject: "Old subject", body: "First wording." })],
    });
    fetchMock.mockImplementation(router(ready({ current: withHistory })));
    const user = userEvent.setup();
    render(<DraftStudio />);
    await openJane(user);

    await user.click(screen.getByText("Version history (2)"));
    expect(screen.queryByRole("button", { name: "Use version 2" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Use version 1" }));

    expect(screen.getByLabelText("Message")).toHaveValue("First wording.");
    expect(screen.getByText(/Save it to make it the current version/)).toBeVisible();
    // QA nit on #55: with unsaved changes another version cannot overwrite the editor.
    expect(screen.getByRole("button", { name: "Use version 1" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByText("Saved as a new version.")).toBeVisible();
    const put = calls().find((call) => call.method === "PUT");
    expect(put?.body).toEqual({ subject: "Old subject", body: "First wording." });
  });

  describe("sender picker (Phase 9d)", () => {
    const ACCOUNTS = [
      { id: 3, provider: "gmail", email: "asha.rao@gmail.com", display_name: "Asha Rao", scopes: [], connected_at: "2026-11-29T10:00:00Z" },
      { id: 4, provider: "gmail", email: "asha.lab@gmail.com", display_name: null, scopes: [], connected_at: "2026-11-29T10:00:00Z" },
    ];

    it("offers a retry when the account list fails instead of hiding the picker (QA nit on #59)", async () => {
      const state = ready({ gmail: true, accounts: ACCOUNTS, accountsFail: true });
      fetchMock.mockImplementation(router(state));
      const user = userEvent.setup();
      render(<DraftStudio />);
      await openJane(user);

      expect(screen.getByText(/Gmail accounts could not be loaded/)).toBeVisible();
      expect(screen.queryByLabelText("Send from")).toBeNull();

      state.accountsFail = false;
      await user.click(screen.getByRole("button", { name: "Try again" }));
      expect(await screen.findByLabelText("Send from")).toBeVisible();
      expect(screen.queryByText(/could not be loaded/)).toBeNull();
    });

    it("is hidden when Gmail is off on this server", async () => {
      fetchMock.mockImplementation(router(ready()));
      const user = userEvent.setup();
      render(<DraftStudio />);
      await openJane(user);

      expect(screen.queryByLabelText("Send from")).toBeNull();
      expect(screen.queryByText(/No Gmail account connected/)).toBeNull();
    });

    it("links to the accounts page when no account is connected", async () => {
      fetchMock.mockImplementation(router(ready({ gmail: true })));
      const user = userEvent.setup();
      render(<DraftStudio />);
      await openJane(user);

      expect(screen.getByText(/No Gmail account connected/)).toBeVisible();
      expect(screen.getByRole("link", { name: "Connect a Gmail account" })).toHaveAttribute("href", "/accounts");
    });

    it("chooses the sending account, says the approval was cleared, and locks while dirty", async () => {
      const state = ready({ gmail: true, accounts: ACCOUNTS });
      state.current = { ...state.current, approval: { version_no: 1, content_sha256: "x", approved_at: "2026-11-28T11:00:00Z" } };
      fetchMock.mockImplementation(router(state));
      const user = userEvent.setup();
      render(<DraftStudio />);
      await openJane(user);

      const picker = screen.getByLabelText("Send from");
      expect(picker).toHaveValue("");
      expect(screen.getByRole("option", { name: "Asha Rao <asha.rao@gmail.com>" })).toBeInTheDocument();
      expect(screen.getByRole("option", { name: "asha.lab@gmail.com" })).toBeInTheDocument();

      await user.selectOptions(picker, "4");

      expect(await screen.findByText(/sent from asha.lab@gmail.com\. The change cleared your approval/)).toBeVisible();
      expect(screen.getByLabelText("Send from")).toHaveValue("4");
      const put = calls().find((call) => call.url.endsWith("/sender"));
      expect(put?.body).toEqual({ account_id: 4 });

      await user.type(screen.getByLabelText("Message"), " more");
      expect(screen.getByLabelText("Send from")).toBeDisabled();
    });
  });

  it("shows a Sent badge for a draft whose latest send went out (Phase 10e)", async () => {
    const summary = {
      id: 5, target_id: 11, target_name: "Jane Doe", subject: "s", version_no: 2, recipient: "jane.doe@cs.example.edu",
      flag_count: 0, approved: true, send_status: "sent", updated_at: "2026-11-29T10:00:00Z",
    };
    fetchMock.mockImplementation(router(ready({ drafts: [summary] })));
    render(<DraftStudio />);

    expect(await screen.findByText("Sent")).toBeVisible();
    expect(screen.queryByText("Approved")).toBeNull();
  });

  it("marks a prepared follow-up in the list and explains it in the editor (Phase 11d)", async () => {
    const summary = {
      id: 5, target_id: 11, target_name: "Jane Doe", subject: "Re: s", version_no: 3, recipient: "jane.doe@cs.example.edu",
      flag_count: 0, approved: false, send_status: "sent", follow_up: true, updated_at: "2026-12-14T10:00:00Z",
    };
    const current = version(3, { subject: "Re: Research internship inquiry", follow_up_of_send_id: 9 });
    fetchMock.mockImplementation(router(ready({ drafts: [summary], current: draft({ current, history: [current] }) })));
    const user = userEvent.setup();
    render(<DraftStudio />);

    expect(await screen.findByText("Follow-up ready")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /draft for Jane Doe/ }));
    expect(await screen.findByTestId("follow-up-hint")).toHaveTextContent("reply tracking found no reply");
    expect(screen.getByRole("button", { name: "Skip this follow-up" })).toBeEnabled();
  });
});

