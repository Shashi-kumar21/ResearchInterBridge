// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { BatchReview } from "./batch-review";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function entry(id: number, name: string) {
  return {
    id,
    target_type: "faculty",
    target_id: 10 + id,
    target_name: name,
    status: "shortlisted",
    snapshot: null,
    current: null,
    created_at: "2026-12-01T10:00:00Z",
    updated_at: "2026-12-01T10:00:00Z",
  };
}

function review(id: number, professor: string, overrides: Record<string, unknown> = {}) {
  return {
    draft_id: id,
    version_no: 1,
    target_id: 10 + id,
    professor,
    university: "Example University",
    recipient: `p${id}@cs.example.edu`,
    subject: `Research internship inquiry ${id}`,
    body: "Dear Professor,\n\nYour paper <script>alert(1)</script> caught my interest.",
    sender_email: "asha.rao@gmail.com",
    cv_label: "Original CV from 2026-11-30",
    evidence: [{ claim: "Paper: X", source: "https://doi.org/1" }],
    flags: [],
    lint: [],
    approved: false,
    zone: "Europe/Berlin",
    recommended_at: "2026-12-02T08:00:00Z",
    recommended_reasons: [],
    ...overrides,
  };
}

interface Server {
  reviews: ReturnType<typeof review>[];
  calls: { url: string; method: string; body: unknown }[];
}

function serve(server: Server) {
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    server.calls.push({ url, method, body });
    if (url.includes("/api/shortlist")) {
      return Promise.resolve(json({ items: [entry(1, "Jane Doe"), entry(2, "Ravi Iyer"), entry(3, "Mei Chen")] }));
    }
    if (url.endsWith("/api/drafts") && method === "GET") {
      // Ravi already has a draft (id 2): it must be reused, never regenerated.
      return Promise.resolve(json({ drafts: [{ id: 2, target_id: 12, target_name: "Ravi Iyer", subject: "s", version_no: 1, recipient: null, flag_count: 0, approved: false, updated_at: "x" }] }));
    }
    if (url.endsWith("/api/batch/generate")) {
      return Promise.resolve(
        json({ items: body.faculty_ids.map((id: number) => ({ id, ok: true, code: null, message: null, draft_id: id - 10, send_id: null, send_after: null })) }),
      );
    }
    if (url.includes("/api/batch/review")) {
      return Promise.resolve(json({ items: server.reviews }));
    }
    if (url.endsWith("/api/batch/approve")) {
      server.reviews = server.reviews.map((r) =>
        body.items.some((i: { draft_id: number }) => i.draft_id === r.draft_id) && r.lint.length === 0 ? { ...r, approved: true } : r,
      );
      return Promise.resolve(
        json({
          items: body.items.map((i: { draft_id: number }) => {
            const r = server.reviews.find((x) => x.draft_id === i.draft_id)!;
            return r.approved
              ? { id: i.draft_id, ok: true, code: null, message: null, draft_id: i.draft_id, send_id: null, send_after: null }
              : { id: i.draft_id, ok: false, code: "draft_lint_blocked", message: "x", draft_id: i.draft_id, send_id: null, send_after: null };
          }),
        }),
      );
    }
    if (url.endsWith("/api/batch/send/preview")) {
      return Promise.resolve(
        json({
          items: body.draft_ids.map((id: number) => ({ id, ok: true, code: id === 3 ? "university_cap" : null, message: null, draft_id: id, send_id: null, send_after: "2026-12-02T08:00:00Z" })),
          summary: { scheduled: 1, university_cap: 1 },
        }),
      );
    }
    if (url.endsWith("/api/batch/send")) {
      return Promise.resolve(
        json({ items: body.draft_ids.map((id: number) => ({ id, ok: true, code: null, message: null, draft_id: id, send_id: 100 + id, send_after: "2026-12-02T08:00:00Z" })) }),
      );
    }
    if (/\/api\/drafts\/\d+$/.test(url) && method === "PUT") {
      server.reviews = server.reviews.map((r) => (url.endsWith(`/${r.draft_id}`) ? { ...r, subject: body.subject, version_no: r.version_no + 1, approved: false } : r));
      return Promise.resolve(json({}));
    }
    return Promise.resolve(json({ error: { code: "not_found", message: "no route" } }, 404));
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

async function prepared(server: Server) {
  const user = userEvent.setup();
  render(<BatchReview />);
  for (const name of ["Jane Doe", "Ravi Iyer", "Mei Chen"]) {
    await user.click(await screen.findByLabelText(name));
  }
  await user.click(screen.getByRole("button", { name: "Review 3 drafts" }));
  await screen.findByRole("heading", { name: "2. Review each email" });
  return { user, server };
}

describe("BatchReview", () => {
  it("reuses existing drafts, generates the rest, and shows each card with escaped text", async () => {
    const server: Server = { reviews: [review(1, "Jane Doe"), review(2, "Ravi Iyer"), review(3, "Mei Chen")], calls: [] };
    serve(server);
    await prepared(server);

    const generate = server.calls.find((c) => c.url.endsWith("/api/batch/generate"));
    expect(generate?.body).toEqual({ faculty_ids: [11, 13] }); // Ravi's draft is reused
    const card = screen.getByRole("listitem", { name: "Draft for Jane Doe" });
    expect(within(card).getByText(/To: p1@cs.example.edu · From: asha.rao@gmail.com · Original CV/)).toBeVisible();
    expect(within(card).getByText(/Planned: .* their time \(.* your time\)/)).toBeVisible();
    expect(within(card).getByText(/<script>alert\(1\)<\/script>/)).toBeVisible();
    expect(document.querySelector("script")).toBeNull();
  });

  it("approves exactly the listed drafts and versions after a confirm, and reports per card", async () => {
    const server: Server = {
      reviews: [review(1, "Jane Doe"), review(2, "Ravi Iyer", { version_no: 3 }), review(3, "Mei Chen", { lint: [{ code: "spam_phrase", level: "block", message: "Remove spam phrases." }] })],
      calls: [],
    };
    serve(server);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { user } = await prepared(server);

    await user.click(screen.getByRole("button", { name: "Exclude Jane Doe from this batch" }));
    await user.click(screen.getByRole("button", { name: "Approve 2 selected" }));

    expect(confirm.mock.calls[0]?.[0]).toContain("• Ravi Iyer — version 3");
    expect(confirm.mock.calls[0]?.[0]).toContain("• Mei Chen — version 1");
    expect(confirm.mock.calls[0]?.[0]).not.toContain("Jane Doe");
    const approve = server.calls.find((c) => c.url.endsWith("/api/batch/approve"));
    expect(approve?.body).toEqual({ items: [{ draft_id: 2, version_no: 3 }, { draft_id: 3, version_no: 1 }] });
    const ravi = screen.getByRole("listitem", { name: "Draft for Ravi Iyer" });
    await waitFor(() => expect(within(ravi).getByText("Approved.")).toBeVisible());
    const mei = screen.getByRole("listitem", { name: "Draft for Mei Chen" });
    expect(within(mei).getByText("A “Must fix” check blocks approval.")).toBeVisible();
    expect(within(screen.getByRole("listitem", { name: "Draft for Jane Doe" })).getByText("Excluded")).toBeVisible();
  });

  it("shows the dry-run summary before scheduling, then per-professor results", async () => {
    const server: Server = { reviews: [review(1, "Jane Doe", { approved: true }), review(3, "Mei Chen", { approved: true })], calls: [] };
    serve(server);
    const { user } = await prepared(server);

    const schedule = screen.getByRole("button", { name: "Schedule all at recommended times" });
    expect(schedule).toBeDisabled(); // only after the dry run
    await user.click(screen.getByRole("button", { name: "Check the schedule" }));

    expect(await screen.findByTestId("batch-preview")).toHaveTextContent(
      "Before you schedule: 1 will be scheduled at each professor’s recommended time; 1 held to the next working day (5 per university per day).",
    );
    expect(server.calls.filter((c) => c.url.endsWith("/api/batch/send"))).toHaveLength(0);
    // Changing the batch clears the dry run, so the summary always matches (QA nit on #72).
    await user.click(screen.getByRole("button", { name: "Exclude Jane Doe from this batch" }));
    expect(screen.queryByTestId("batch-preview")).toBeNull();
    expect(schedule).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Include Jane Doe in this batch" }));
    await user.click(screen.getByRole("button", { name: "Check the schedule" }));
    await screen.findByTestId("batch-preview");
    await user.click(schedule);

    expect(await screen.findByText(/2 of 2 emails scheduled/)).toBeVisible();
    expect(within(screen.getByRole("listitem", { name: "Draft for Mei Chen" })).getByText(/Scheduled for .* your time\./)).toBeVisible();
  });

  it("edits a card inline with explicit approval-cleared copy", async () => {
    const server: Server = { reviews: [review(1, "Jane Doe", { approved: true })], calls: [] };
    serve(server);
    const user = userEvent.setup();
    render(<BatchReview />);
    await user.click(await screen.findByLabelText("Jane Doe"));
    await user.click(screen.getByRole("button", { name: "Review 1 drafts" }));

    await user.click(await screen.findByRole("button", { name: "Edit the draft for Jane Doe" }));
    expect(screen.getByText("Saving creates a new version and clears this draft’s approval.")).toBeVisible();
    const subject = screen.getByLabelText("Subject");
    await user.clear(subject);
    await user.type(subject, "Better subject");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(await screen.findByText("Saved as a new version; approve it again.")).toBeVisible();
    expect(screen.getByText("Version 2")).toBeVisible();
  });

  it("makes no requests while idle (no polling)", async () => {
    const server: Server = { reviews: [], calls: [] };
    serve(server);
    render(<BatchReview />);
    await screen.findByLabelText("Jane Doe");
    const before = server.calls.length;
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(server.calls.length).toBe(before);
  });
});
