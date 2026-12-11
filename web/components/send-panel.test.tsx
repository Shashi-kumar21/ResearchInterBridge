// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { bothZones, describeSend, describeSendError, formatClock, formatZoned } from "@/lib/send-copy";
import { ApiError, type SendRecord, type SendTiming } from "@/lib/api";

import { SendPanel } from "./send-panel";

const fetchMock = vi.fn();
const NOW = new Date("2026-11-29T12:00:00Z").getTime();

function record(overrides: Partial<SendRecord> = {}): SendRecord {
  return {
    id: 9,
    draft_id: 5,
    version_no: 2,
    status: "queued",
    send_after: new Date(NOW + 60_000).toISOString(),
    attempts: 0,
    error_code: null,
    created_at: new Date(NOW).toISOString(),
    updated_at: new Date(NOW).toISOString(),
    ...overrides,
  };
}

function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

interface Server {
  sends: SendRecord[];
  allowance: { plan: "free" | "established"; daily_cap: number; day_left: number };
  onSend?: (body: { confirm_resend: boolean; when?: string }) => Response;
  timing?: SendTiming;
}

function serve(server: Server) {
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (url.endsWith("/timing") && server.timing) {
      return Promise.resolve(json(server.timing));
    }
    if (url.endsWith("/timezone") && method === "PUT" && server.timing) {
      const body = JSON.parse(String(init?.body));
      server.timing = { ...server.timing, zone: body.zone, zone_source: "confirmed", zone_options: [], recipient_now: new Date(NOW).toISOString() };
      return Promise.resolve(json(server.timing));
    }
    if (url.endsWith("/sends") && method === "GET") {
      return Promise.resolve(json({ sends: server.sends, allowance: server.allowance }));
    }
    if (url.endsWith("/send") && method === "POST") {
      const body = JSON.parse(String(init?.body));
      if (server.onSend) {
        return Promise.resolve(server.onSend(body));
      }
      const created = record();
      server.sends = [created, ...server.sends];
      server.allowance = { ...server.allowance, day_left: server.allowance.day_left - 1 };
      return Promise.resolve(json(created, 202));
    }
    if (/\/api\/sends\/\d+$/.test(url) && method === "DELETE") {
      server.sends = [{ ...server.sends[0]!, status: "cancelled", error_code: "undone" }, ...server.sends.slice(1)];
      return Promise.resolve(json(server.sends[0]));
    }
    return Promise.resolve(json({ error: { code: "not_found", message: "x" } }, 404));
  });
}

function gets(): number {
  return fetchMock.mock.calls.filter(([, init]) => ((init as RequestInit | undefined)?.method ?? "GET") === "GET").length;
}

function panel(overrides: Partial<Parameters<typeof SendPanel>[0]> = {}) {
  const onStatus = vi.fn();
  render(
    <SendPanel
      draftId={5}
      approvedVersion={2}
      locked={false}
      onStatus={onStatus}
      onSignedOut={() => undefined}
      {...overrides}
    />,
  );
  return onStatus;
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("SendPanel", () => {
  it("renders nothing for an unapproved draft that was never sent", async () => {
    serve({ sends: [], allowance: { plan: "free", daily_cap: 20, day_left: 10 } });
    const { container } = render(
      <SendPanel draftId={5} approvedVersion={null} locked={false} onStatus={() => undefined} onSignedOut={() => undefined} />,
    );
    await flush();

    expect(container).toBeEmptyDOMElement();
  });

  it("shows the sends left, queues with a local countdown and fetches the status after the window", async () => {
    const server: Server = { sends: [], allowance: { plan: "free", daily_cap: 20, day_left: 10 } };
    serve(server);
    const onStatus = panel();
    await flush();
    expect(screen.getByText(/You can send 10 more today \(Free plan: 20 a day, always free\)/)).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Send this email" }));
    await flush();
    await flush();
    const post = fetchMock.mock.calls.find(([, init]) => (init as RequestInit)?.method === "POST");
    expect(JSON.parse(String((post?.[1] as RequestInit).body))).toEqual({ confirm_resend: false, when: "now" });
    // The live region has a stable sentence; the countdown sits outside it (QA n2 on #64).
    expect(screen.getByRole("status")).toHaveTextContent("Queued. It will be sent after the 60-second undo window.");
    expect(screen.getByTestId("send-countdown")).toHaveTextContent("Sending in 60 s. You can still undo.");
    expect(screen.getByTestId("send-countdown")).toHaveAttribute("aria-hidden", "true");
    expect(onStatus).toHaveBeenLastCalledWith("queued");
    expect(screen.queryByRole("button", { name: "Send this email" })).toBeNull();

    const before = gets();
    await act(async () => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByTestId("send-countdown")).toHaveTextContent("Sending in 57 s.");
    expect(screen.getByRole("status")).toHaveTextContent("Queued.");
    expect(screen.getByRole("button", { name: "Undo send (57 seconds left)" })).toBeVisible();
    await act(async () => {
      vi.advanceTimersByTime(50_000);
    });
    expect(gets()).toBe(before); // no server polling during the countdown

    server.sends = [{ ...server.sends[0]!, status: "sent", updated_at: new Date(NOW + 62_000).toISOString() }];
    await act(async () => {
      vi.advanceTimersByTime(15_000);
    });
    await flush();
    expect(gets()).toBe(before + 1); // one fetch after send_after
    expect(screen.getByRole("status")).toHaveTextContent("Sent on 2026-11-29. It is in your Gmail Sent folder.");
    expect(onStatus).toHaveBeenLastCalledWith("sent");

    await act(async () => {
      vi.advanceTimersByTime(600_000);
    });
    expect(gets()).toBe(before + 1); // settled: nothing more
  });

  it("re-checks at most three times while still queued, then offers Check status (QA n1 on #64)", async () => {
    const server: Server = {
      sends: [record({ send_after: new Date(NOW + 2_000).toISOString() })],
      allowance: { plan: "free", daily_cap: 20, day_left: 9 },
    };
    serve(server);
    panel();
    await flush();
    const before = gets();

    for (const delay of [2_000 + 5_000, 10_000, 20_000]) {
      await act(async () => {
        vi.advanceTimersByTime(delay);
      });
      await flush();
    }
    expect(gets()).toBe(before + 3);
    expect(screen.getByRole("status")).toHaveTextContent("Sending now…");
    const check = screen.getByRole("button", { name: "Check status" });

    await act(async () => {
      vi.advanceTimersByTime(600_000);
    });
    expect(gets()).toBe(before + 3); // bounded: no more automatic checks

    server.sends = [{ ...server.sends[0]!, status: "sent" }];
    fireEvent.click(check);
    await flush();
    await flush();
    expect(gets()).toBe(before + 4);
    expect(screen.getByRole("status")).toHaveTextContent("Sent on");
    expect(screen.queryByRole("button", { name: "Check status" })).toBeNull();
  });

  it("checks a row that is already sending when the panel opens", async () => {
    const server: Server = {
      sends: [record({ status: "sending", send_after: new Date(NOW - 10_000).toISOString() })],
      allowance: { plan: "free", daily_cap: 20, day_left: 9 },
    };
    serve(server);
    panel();
    await flush();
    const before = gets();
    server.sends = [{ ...server.sends[0]!, status: "sent" }];

    await act(async () => {
      vi.advanceTimersByTime(5_000);
    });
    await flush();

    expect(gets()).toBe(before + 1);
    expect(screen.getByRole("status")).toHaveTextContent("Sent on");
  });

  it("offers resume and cancel for a paused send", async () => {
    const server: Server = {
      sends: [record({ status: "paused", error_code: "gmail_reauth_needed" })],
      allowance: { plan: "free", daily_cap: 20, day_left: 19 },
    };
    serve(server);
    const base = fetchMock.getMockImplementation();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/resume")) {
        server.sends = [{ ...server.sends[0]!, status: "queued", error_code: null }];
        return Promise.resolve(json(server.sends[0]));
      }
      return base!(input, init);
    });
    panel();
    await flush();
    expect(screen.getByRole("status")).toHaveTextContent("Paused. Google asked you to reconnect");
    expect(screen.getByRole("link", { name: "Reconnect or manage accounts" })).toHaveAttribute("href", "/accounts");

    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    await flush();
    await flush();

    expect(screen.getByRole("button", { name: /Undo send/ })).toBeVisible();
  });

  it("undoes a queued send", async () => {
    serve({ sends: [record()], allowance: { plan: "free", daily_cap: 20, day_left: 9 } });
    panel();
    await flush();

    fireEvent.click(screen.getByRole("button", { name: /Undo send/ }));
    await flush();
    await flush();

    expect(screen.getByRole("status")).toHaveTextContent("You undid this send. Nothing was sent.");
    expect(screen.getByRole("button", { name: "Send this email" })).toBeEnabled();
  });

  it("warns about an unknown outcome and asks before sending again", async () => {
    const posts: boolean[] = [];
    const server: Server = {
      sends: [record({ status: "unknown", error_code: "gmail_outcome_unknown" })],
      allowance: { plan: "free", daily_cap: 20, day_left: 9 },
      onSend: (body) => {
        posts.push(body.confirm_resend);
        return body.confirm_resend
          ? json(record({ id: 10 }), 202)
          : json({ error: { code: "send_outcome_unknown", message: "x" } }, 409);
      },
    };
    serve(server);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    panel();
    await flush();
    expect(screen.getByRole("status")).toHaveTextContent("Check your Gmail Sent folder before sending it again.");

    fireEvent.click(screen.getByRole("button", { name: "Send again…" }));
    await flush();
    await flush();
    await flush();

    expect(confirm.mock.calls[0]?.[0]).toMatch(/Sent folder/);
    expect(posts).toEqual([false, true]);
  });

  it("does not resend when the student cancels the confirmation", async () => {
    const posts: boolean[] = [];
    serve({
      sends: [record({ status: "unknown" })],
      allowance: { plan: "free", daily_cap: 20, day_left: 9 },
      onSend: (body) => {
        posts.push(body.confirm_resend);
        return json({ error: { code: "send_outcome_unknown", message: "x" } }, 409);
      },
    });
    vi.spyOn(window, "confirm").mockReturnValue(false);
    panel();
    await flush();

    fireEvent.click(screen.getByRole("button", { name: "Send again…" }));
    await flush();
    await flush();

    expect(posts).toEqual([false]);
  });

  it("shows a cap error with the time sending is possible again", async () => {
    serve({
      sends: [],
      allowance: { plan: "free", daily_cap: 20, day_left: 9 },
      onSend: () => json({ error: { code: "send_limit_day", message: "x" } }, 429, { "Retry-After": "600" }),
    });
    panel();
    await flush();

    fireEvent.click(screen.getByRole("button", { name: "Send this email" }));
    await flush();
    await flush();

    const at = formatClock(new Date(NOW + 600_000));
    expect(screen.getByRole("alert")).toHaveTextContent(`daily sending limit. You can send again at ${at}.`);
  });

  it("disables Send when a cap is reached or the editor is locked", async () => {
    serve({ sends: [], allowance: { plan: "free", daily_cap: 20, day_left: 0 } });
    panel();
    await flush();
    expect(screen.getByRole("button", { name: "Send this email" })).toBeDisabled();
    cleanup();

    serve({ sends: [], allowance: { plan: "free", daily_cap: 20, day_left: 10 } });
    panel({ locked: true });
    await flush();
    expect(screen.getByRole("button", { name: "Send this email" })).toBeDisabled();
  });
});

describe("SendPanel timing (Phase 10h)", () => {
  const TIMING: SendTiming = {
    zone: "Europe/Berlin",
    zone_source: "country",
    country_code: "DE",
    zone_options: [],
    recipient_now: new Date(NOW).toISOString(),
    advice_now: ["after working hours", "weekend"],
    recommended_at: "2026-11-30T08:00:00Z",
    recommended_reasons: ["after working hours", "weekend"],
  };

  it("shows the professor's time, the advice and both send choices", async () => {
    const posts: (string | undefined)[] = [];
    const server: Server = {
      sends: [],
      allowance: { plan: "free", daily_cap: 20, day_left: 20 },
      timing: TIMING,
      onSend: (body) => {
        posts.push(body.when);
        return json(record({ send_after: "2026-11-30T08:00:00Z" }), 202);
      },
    };
    serve(server);
    panel();
    await flush();

    expect(screen.getByText(`Professor’s local time: ${formatZoned(new Date(NOW), "Europe/Berlin")} (Europe/Berlin).`)).toBeVisible();
    expect(screen.getByTestId("send-advice")).toHaveTextContent("Not ideal right now: after working hours; weekend. You can still send now.");
    expect(screen.getByRole("button", { name: "Send now" })).toBeEnabled();
    const later = screen.getByRole("button", { name: `Send at ${bothZones("2026-11-30T08:00:00Z", "Europe/Berlin")}` });

    fireEvent.click(later);
    await flush();
    await flush();
    expect(posts).toEqual(["recommended"]);
  });

  it("shows a scheduled send with both zones and a cancel button, without ticking", async () => {
    serve({
      sends: [record({ send_after: "2026-11-30T08:00:00Z" })],
      allowance: { plan: "free", daily_cap: 20, day_left: 19 },
      timing: TIMING,
    });
    panel();
    await flush();
    await flush();

    expect(screen.getByRole("status")).toHaveTextContent(`Scheduled for ${bothZones("2026-11-30T08:00:00Z", "Europe/Berlin")}. You can cancel it until then.`);
    expect(screen.getByRole("button", { name: "Cancel scheduled send" })).toBeVisible();
    expect(screen.queryByTestId("send-countdown")).toBeNull();
  });

  it("asks once for the timezone in a multi-zone country", async () => {
    const server: Server = {
      sends: [],
      allowance: { plan: "free", daily_cap: 20, day_left: 20 },
      timing: { ...TIMING, zone: null, zone_source: null, country_code: "US", zone_options: ["America/New_York", "America/Los_Angeles"], recipient_now: null, advice_now: [], recommended_at: null },
    };
    serve(server);
    panel();
    await flush();
    expect(screen.getByRole("button", { name: "Send this email" })).toBeEnabled(); // send now still works

    fireEvent.change(screen.getByLabelText("Professor’s timezone"), { target: { value: "America/Los_Angeles" } });
    fireEvent.click(screen.getByRole("button", { name: "Save timezone" }));
    await flush();
    await flush();

    expect(screen.queryByLabelText("Professor’s timezone")).toBeNull();
    expect(screen.getByText(/America\/Los_Angeles/)).toBeVisible();
  });
});

describe("send copy", () => {
  it.each([
    [{ status: "sending" }, "Sending now…"],
    [{ status: "queued", attempts: 1 }, "Gmail was busy. Retrying automatically in 60 s."],
    [{ status: "cancelled", error_code: "draft_changed" }, "the draft changed after you clicked Send"],
    [{ status: "cancelled", error_code: "approval_withdrawn" }, "you withdrew the approval"],
    [{ status: "failed", error_code: "gmail_reauth_needed" }, "reconnect this Gmail account"],
    [{ status: "failed", error_code: "gmail_service_misconfigured" }, "operator has been alerted"],
    [{ status: "failed", error_code: "something_new" }, "Not sent. Try again."],
    [{ status: "paused", error_code: "gmail_reauth_needed" }, "Paused. Google asked you to reconnect"],
    [{ status: "queued", hold_reason: "university_cap" }, "at most 5 emails per university per day."],
    [{ status: "queued", hold_reason: "spacing" }, "at least 90 seconds apart"],
  ] as const)("describes %o", (overrides, text) => {
    expect(describeSend(record(overrides as Partial<SendRecord>), NOW)).toContain(text);
  });

  it("shows a hold's release time in both zones when the professor's zone is known", () => {
    const held = record({ hold_reason: "university_cap", send_after: "2026-12-02T08:00:00Z" });
    expect(describeSend(held, NOW, "Europe/Berlin")).toBe(
      `Held until ${bothZones("2026-12-02T08:00:00Z", "Europe/Berlin")}: at most 5 emails per university per day. You can still cancel.`,
    );
    expect(describeSend(held, NOW)).toContain(`${formatZoned("2026-12-02T08:00:00Z")} your time`);
  });

  it("describes API errors without raw codes", () => {
    expect(describeSendError(new ApiError("x", { status: 409, code: "too_late" }))).toBe(
      "Too late to undo: this email is already being sent.",
    );
    expect(describeSendError(new ApiError("x", { status: 503, code: "gmail_disabled" }))).toBe(
      "Sending is turned off on this server.",
    );
    expect(
      describeSendError(new ApiError("x", { status: 429, code: "send_limit_day", retryAfterSeconds: 3600 }), NOW),
    ).toContain(`You can send again at ${formatClock(new Date(NOW + 3_600_000))}.`);
  });
});
