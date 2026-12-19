import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import AdminWebhooks, { filtersOf, originOf, parseTerms } from "./AdminWebhooks";

/** Choose `item` from the ⋯ menu of the row named `name` (#1498). */
async function choose(user: ReturnType<typeof renderWithProviders>["user"], name: string, item: string) {
  await user.click(await screen.findByRole("button", { name: `More actions for ${name}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}


const GENERIC = {
  id: "3f1e2d4c-5b6a-4978-8a9b-0c1d2e3f4a5b",
  kind: "generic",
  url: "https://receiver.example.com/hook",
  event_types: ["transaction.posted"],
  active: true,
  has_secret: true,
  filters: { account: "assets.checking", min_amount: "1000", direction: "in" },
  include_corrections: false,
  has_auth_header: true,
  auth_header_name: "Authorization",
  openclaw: null,
  unreadable: [],
};

const OPENCLAW = {
  id: "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d",
  kind: "openclaw",
  url: "https://openclaw.example.com/hooks/agent",
  event_types: ["bill.late"],
  active: false,
  has_secret: false,
  filters: null,
  include_corrections: false,
  has_auth_header: true,
  auth_header_name: "Authorization",
  openclaw: {
    agent_id: "my-agent",
    deliver: null,
    channel: null,
    to: null,
    instruction: "Tell me the amount and date.",
  },
  unreadable: [],
};

const TYPES = [
  { type: "bill.late", last_30_days: 2, has_facts: true },
  { type: "price.stale", last_30_days: 0, has_facts: false },
  { type: "transaction.posted", last_30_days: 41, has_facts: true },
];

function routes(extra: Record<string, unknown> = {}) {
  mockApi({
    "GET /webhooks": ok([GENERIC, OPENCLAW]),
    "GET /webhooks/event-types": ok(TYPES),
    ...(extra as Record<string, ReturnType<typeof ok>>),
  });
}

describe("Settings, events: webhooks (#1014)", () => {
  it("lists webhooks with what they send, never a secret", async () => {
    routes();
    const view = renderWithProviders(<AdminWebhooks />);

    expect(await screen.findByText("https://receiver.example.com/hook")).toBeInTheDocument();
    expect(screen.getByText("Only: account assets.checking · at least 1000 · money in")).toBeInTheDocument();
    expect(
      screen.getByText("signed · sends Authorization · corrections skipped"),
    ).toBeInTheDocument();
    expect(screen.getByText("OpenClaw")).toBeInTheDocument();
    expect(screen.getByText("off")).toBeInTheDocument();
    const { user } = view;
    await user.click(screen.getByRole("button", { name: "More actions for https://openclaw.example.com/hooks/agent" }));
    expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual([
      "Edit…",
      "Send test",
      "Show deliveries",
      "Turn on",
    ]);
  });

  it("adds a webhook with filters, a secret and a header", async () => {
    const create = vi.fn(() => ok(GENERIC, 201));
    routes({ "POST /webhooks": create });
    const { user } = renderWithProviders(<AdminWebhooks />);

    await user.click(await screen.findByRole("button", { name: "Add webhook" }));
    const form = screen.getByRole("form", { name: "Add a webhook" });
    await user.type(within(form).getByLabelText("Address"), "https://receiver.example.com/hook");
    await user.type(within(form).getByLabelText("Signing secret (optional)"), "synthetic-secret");
    await user.type(within(form).getByLabelText("Header value (optional)"), "Bearer abc");
    await user.click(within(form).getByLabelText("All events"));
    await user.click(within(form).getByLabelText(/transaction\.posted/));
    await user.type(within(form).getByLabelText("Account"), "assets.checking");
    await user.type(within(form).getByLabelText("At least"), "1000");
    await user.selectOptions(within(form).getByLabelText("Direction"), "in");
    await user.type(within(form).getByLabelText("Payee or description contains"), "refund, payroll");
    expect(within(form).getByText(/with an amount filter, only events that have an amount are sent/)).toBeInTheDocument();
    expect(within(form).getByText(/can be read by anyone on the way/)).toBeInTheDocument();
    // The once-per-row rule is the webhooks' own: it sits by the box that turns it off (#1052).
    expect(within(form).getByLabelText(/Also send every correction/)).toHaveAccessibleDescription(
      /announces a row once, when it first matches/,
    );
    await user.click(within(form).getByRole("button", { name: "Add" }));

    await waitFor(() => expect(create).toHaveBeenCalled());
    expect(apiMock.POST).toHaveBeenCalledWith("/webhooks", {
      body: {
        kind: "generic",
        url: "https://receiver.example.com/hook",
        event_types: ["transaction.posted"],
        filters: {
          account: "assets.checking",
          min_amount: "1000",
          direction: "in",
          text: ["refund", "payroll"],
        },
        include_corrections: false,
        secret: "synthetic-secret",
        auth_header: { name: "Authorization", value: "Bearer abc" },
      },
    });
    await waitFor(() => expect(screen.queryByRole("form")).not.toBeInTheDocument());
  });

  it("adds an OpenClaw webhook, naming events and what they would cost", async () => {
    const create = vi.fn(() => ok(OPENCLAW, 201));
    routes({ "POST /webhooks": create });
    const { user } = renderWithProviders(<AdminWebhooks />);

    await user.click(await screen.findByRole("button", { name: "Add for OpenClaw" }));
    const form = screen.getByRole("form", { name: "Add a webhook for OpenClaw" });
    // No "all events": every event sent starts an agent turn.
    expect(within(form).queryByLabelText("All events")).not.toBeInTheDocument();
    expect(within(form).getByText(/Choose the events to send/)).toBeInTheDocument();
    await user.type(within(form).getByLabelText("Gateway address"), "https://openclaw.example.com");
    await user.type(within(form).getByLabelText("Hook token"), "synthetic-hook-token");
    await user.type(within(form).getByLabelText("Agent (optional)"), "my-agent");
    await user.type(within(form).getByLabelText("Instruction (optional)"), "Tell me the amount and date.");
    await user.click(within(form).getByLabelText(/bill\.late/));
    await user.click(within(form).getByLabelText(/transaction\.posted/));
    expect(within(form).getByText(/These events fired 43 times in the last 30 days/)).toBeInTheDocument();
    expect(within(form).getByText(/use one for nothing else/)).toBeInTheDocument();
    await user.click(within(form).getByRole("button", { name: "Add" }));

    await waitFor(() => expect(create).toHaveBeenCalled());
    expect(apiMock.POST).toHaveBeenCalledWith("/webhooks", {
      body: {
        kind: "openclaw",
        url: "https://openclaw.example.com",
        event_types: ["bill.late", "transaction.posted"],
        filters: null,
        include_corrections: false,
        openclaw: {
          token: "synthetic-hook-token",
          agent_id: "my-agent",
          channel: null,
          to: null,
          instruction: "Tell me the amount and date.",
        },
      },
    });
  });

  it("edits a webhook: empty secret fields keep what is stored", async () => {
    const update = vi.fn(() => ok(GENERIC));
    routes({ "PATCH /webhooks/{subscription_id}": update });
    const { user } = renderWithProviders(<AdminWebhooks />);

    await choose(user, "https://receiver.example.com/hook", "Edit…");
    const form = screen.getByRole("form", { name: "Edit webhook" });
    expect(within(form).getByLabelText("Signing secret (optional)")).toHaveValue("");
    expect(within(form).getByLabelText("Header value (optional)")).toHaveValue("");
    expect(within(form).getAllByText("Stored encrypted and never shown. Leave empty to keep it.")).toHaveLength(2);
    expect(within(form).getByLabelText("Account")).toHaveValue("assets.checking");
    await user.clear(within(form).getByLabelText("At least"));
    await user.click(within(form).getByLabelText(/Also send every correction/));
    await user.click(within(form).getByLabelText("Remove the header"));
    await user.click(within(form).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(apiMock.PATCH).toHaveBeenCalledWith("/webhooks/{subscription_id}", {
      params: { path: { subscription_id: GENERIC.id } },
      body: {
        url: GENERIC.url,
        event_types: ["transaction.posted"],
        filters: { account: "assets.checking", direction: "in" },
        include_corrections: true,
        auth_header: null,
      },
    });
  });

  it("edits an OpenClaw webhook without sending the token again", async () => {
    const update = vi.fn(() => ok(OPENCLAW));
    routes({ "PATCH /webhooks/{subscription_id}": update });
    const { user } = renderWithProviders(<AdminWebhooks />);

    await choose(user, OPENCLAW.url, "Edit…");
    const form = screen.getByRole("form", { name: "Edit webhook" });
    expect(within(form).getByLabelText("Hook token")).toHaveValue("");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(update).toHaveBeenCalled());
    const body = (apiMock.PATCH.mock.calls[0][1] as { body: { openclaw: Record<string, unknown> } })
      .body;
    expect(body.openclaw).toEqual({
      agent_id: "my-agent",
      channel: null,
      to: null,
      instruction: "Tell me the amount and date.",
    });
  });

  it("asks for the header again when the address moves to another host", async () => {
    const update = vi.fn(() => ok(GENERIC));
    routes({ "PATCH /webhooks/{subscription_id}": update });
    const { user } = renderWithProviders(<AdminWebhooks />);

    await choose(user, GENERIC.url, "Edit…");
    const form = screen.getByRole("form", { name: "Edit webhook" });
    // Another path on the same host: nothing to enter again.
    await user.clear(within(form).getByLabelText("Address"));
    await user.type(within(form).getByLabelText("Address"), "https://receiver.example.com/other");
    expect(within(form).queryByText(/moves to another host/)).not.toBeInTheDocument();
    expect(within(form).getByRole("button", { name: "Save" })).toBeEnabled();
    // Another host: blocked until the value is entered again (or removed).
    await user.clear(within(form).getByLabelText("Address"));
    await user.type(within(form).getByLabelText("Address"), "https://other.example.net/hook");
    expect(within(form).getByText(/moves to another host: enter the header value again/)).toBeInTheDocument();
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(within(form).getByLabelText("Header value (optional)"), "Bearer new-host");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(update).toHaveBeenCalled());
    const body = (apiMock.PATCH.mock.calls[0][1] as { body: Record<string, unknown> }).body;
    expect(body.url).toBe("https://other.example.net/hook");
    expect(body.auth_header).toEqual({ name: "Authorization", value: "Bearer new-host" });
  });

  it("asks for the hook token again when an OpenClaw gateway moves", async () => {
    routes({ "PATCH /webhooks/{subscription_id}": ok(OPENCLAW) });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, OPENCLAW.url, "Edit…");
    const form = screen.getByRole("form", { name: "Edit webhook" });
    await user.clear(within(form).getByLabelText("Gateway address"));
    await user.type(within(form).getByLabelText("Gateway address"), "https://gateway.example.net");
    expect(within(form).getByText(/enter the hook token again/)).toBeInTheDocument();
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(within(form).getByLabelText("Hook token"), "another-token");
    expect(within(form).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("renames the header without its value", async () => {
    const update = vi.fn(() => ok(GENERIC));
    routes({ "PATCH /webhooks/{subscription_id}": update });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, GENERIC.url, "Edit…");
    const form = screen.getByRole("form", { name: "Edit webhook" });
    await user.clear(within(form).getByLabelText("Header name (optional)"));
    await user.type(within(form).getByLabelText("Header name (optional)"), "X-Api-Key");
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(update).toHaveBeenCalled());
    const body = (apiMock.PATCH.mock.calls[0][1] as { body: Record<string, unknown> }).body;
    expect(body.auth_header).toEqual({ name: "X-Api-Key" });
  });

  it("does not save blanks over settings it could not read until confirmed", async () => {
    const update = vi.fn(() => ok(GENERIC));
    mockApi({
      "GET /webhooks": ok([{ ...GENERIC, filters: null, unreadable: ["filters"] }]),
      "GET /webhooks/event-types": ok(TYPES),
      "PATCH /webhooks/{subscription_id}": update,
    });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, GENERIC.url, "Edit…");
    const form = screen.getByRole("form", { name: "Edit webhook" });
    expect(within(form).getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(within(form).getByLabelText("Account", { exact: true }), "assets.checking");
    await user.click(within(form).getByLabelText(/I have entered them again/));
    await user.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(update).toHaveBeenCalled());
  });

  it("explains direction on a transfer", async () => {
    routes();
    const { user } = renderWithProviders(<AdminWebhooks />);
    await user.click(await screen.findByRole("button", { name: "Add webhook" }));
    expect(
      screen.getByText(/A transfer between your own accounts is neither in nor out/),
    ).toBeInTheDocument();
  });

  it("says why a save was refused", async () => {
    routes({ "POST /webhooks": fail(422, "url must be http(s)") });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await user.click(await screen.findByRole("button", { name: "Add webhook" }));
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText("url must be http(s)")).toBeInTheDocument();
  });

  it("sends a test and shows what the receiver answered", async () => {
    routes({
      "POST /webhooks/{subscription_id}/test": ok({
        delivered: true,
        response_status: 204,
        error: null,
      }),
    });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, GENERIC.url, "Send test");
    expect(await screen.findByText("Test sent: the receiver answered 204.")).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/webhooks/{subscription_id}/test", {
      params: { path: { subscription_id: GENERIC.id } },
    });
  });

  it("says when a test reached nothing", async () => {
    routes({
      "POST /webhooks/{subscription_id}/test": ok({
        delivered: false,
        response_status: null,
        error: "timeout",
      }),
    });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, GENERIC.url, "Send test");
    expect(await screen.findByText("Test not delivered: timeout.")).toBeInTheDocument();
  });

  it("shows recent deliveries with their status", async () => {
    routes({
      "GET /webhooks/{subscription_id}/deliveries": ok([
        {
          id: "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
          event_id: "1b2c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e",
          status: "delivered",
          attempts: 1,
          response_status: 200,
          last_attempt_at: "2026-11-30T10:00:00Z",
          next_attempt_at: "2026-11-30T10:00:00Z",
          unreadable_since: null,
          skipped_at: null,
        },
        {
          id: "2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f",
          event_id: "3d4e5f6a-7b8c-4d9e-8f0a-1b2c3d4e5f6a",
          status: "pending",
          attempts: 2,
          response_status: 503,
          last_attempt_at: "2026-11-30T10:05:00Z",
          next_attempt_at: "2026-11-30T10:21:00Z",
          unreadable_since: null,
          skipped_at: null,
        },
      ]),
    });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, GENERIC.url, "Show deliveries");
    const table = await screen.findByRole("table", { name: `Recent deliveries to ${GENERIC.url}` });
    expect(within(table).getByText("delivered")).toBeInTheDocument();
    expect(within(table).getByText("retrying")).toBeInTheDocument();
    expect(within(table).getByText("503")).toBeInTheDocument();
  });

  it("turns a webhook off and back on", async () => {
    const off = vi.fn(() => ok({ status: "deactivated" }));
    const on = vi.fn(() => ok({ ...OPENCLAW, active: true }));
    routes({
      "DELETE /webhooks/{subscription_id}": off,
      "PATCH /webhooks/{subscription_id}": on,
    });
    const { user } = renderWithProviders(<AdminWebhooks />);
    await choose(user, GENERIC.url, "Turn off");
    await waitFor(() => expect(off).toHaveBeenCalled());
    await choose(user, OPENCLAW.url, "Turn on");
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/webhooks/{subscription_id}", {
        params: { path: { subscription_id: OPENCLAW.id } },
        body: { active: true },
      }),
    );
  });

  it("says when a webhook's stored values cannot be read", async () => {
    mockApi({
      "GET /webhooks": ok([{ ...GENERIC, filters: null, unreadable: ["filters"] }]),
      "GET /webhooks/event-types": ok(TYPES),
    });
    renderWithProviders(<AdminWebhooks />);
    expect(
      await screen.findByText(/Purser cannot read this webhook's filters: nothing is sent/),
    ).toBeInTheDocument();
  });

  it("says plainly when a receiver stopped accepting deliveries, and since when (#1021)", async () => {
    mockApi({
      "GET /webhooks": ok([
        { ...GENERIC, failing_since: "2026-11-28T11:00:00Z", given_up: 3 },
        { ...OPENCLAW, failing_since: null, given_up: 0 },
      ]),
      "GET /webhooks/event-types": ok(TYPES),
    });
    renderWithProviders(<AdminWebhooks />);
    const line = await screen.findByText(/Its receiver has not accepted a delivery since/);
    expect(line).toHaveTextContent(/2026/);
    expect(line).toHaveTextContent(/3 deliveries given up\.$/);
    expect(screen.getAllByText(/has not accepted a delivery/)).toHaveLength(1);
  });

  it("shows an empty list and the two ways to add one", async () => {
    mockApi({ "GET /webhooks": ok([]), "GET /webhooks/event-types": ok(TYPES) });
    renderWithProviders(<AdminWebhooks />);
    expect(await screen.findByText("No webhooks yet.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add webhook" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add for OpenClaw" })).toBeInTheDocument();
  });

  it("compares addresses by scheme, host and port", () => {
    expect(originOf("https://a.example.com/x")).toBe(originOf("https://a.example.com:443/y"));
    expect(originOf("https://a.example.com")).not.toBe(originOf("https://a.example.com:8443"));
    expect(originOf("http://a.example.com")).not.toBe(originOf("https://a.example.com"));
  });

  it("reads filter text the way the form sends it", () => {
    expect(parseTerms(" refund ,payroll\n\n")).toEqual(["refund", "payroll"]);
    const empty = {
      url: "",
      allEvents: false,
      eventTypes: [],
      account: " ",
      category: "",
      minAmount: "",
      maxAmount: "",
      direction: "" as const,
      text: "",
      includeCorrections: false,
      secret: "",
      removeSecret: false,
      headerName: "",
      headerValue: "",
      removeHeader: false,
      token: "",
      agentId: "",
      channel: "",
      to: "",
      instruction: "",
    };
    expect(filtersOf(empty)).toBeNull();
    expect(filtersOf({ ...empty, maxAmount: "50.00", direction: "out" })).toEqual({
      max_amount: "50.00",
      direction: "out",
    });
  });
});
