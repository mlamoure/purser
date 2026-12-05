import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { configOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import EventSubscriptions, { parseOrigins } from "./EventSubscriptions";

const OWNER = "7e1d2c3b-4a5f-4b6c-8d7e-9f0a1b2c3d4e";

const SUBSCRIPTION = {
  id: "5b0c6f3e-2a7d-4f61-9c1e-8d2f4a6b7c90",
  handle: "sub_0123456789abcdef0123456789abcdef",
  event: "bill.late",
  arguments: { account: "assets.checking", withhold: ["amount"] },
  origin: "https://agent-gateway.example.com",
  token_id: OWNER,
  token_name: "my-agent",
  status: "active",
  end_reason: null,
  created_at: "2026-11-28T10:00:00Z",
  expires_at: "2026-11-29T10:00:00Z",
  last_delivery_at: null,
  last_error: "timeout",
  failed_since: "2026-11-28T11:00:00Z",
  held_since: null,
  events_unreadable: 0,
  events_skipped: 0,
};

describe("Settings, event subscriptions (#721)", () => {
  it("lists the agents' subscriptions and ends one", async () => {
    const remove = vi.fn(() => ok({ status: "ended" }));
    mockApi({
      "GET /config": ok(configOut({ event_callback_origins: ["https://agent-gateway.example.com"] })),
      "GET /events/subscriptions": ok([SUBSCRIPTION]),
      "GET /events/callback-requests": ok([]),
      "DELETE /events/subscriptions/{subscription_id}": remove,
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    renderWithProviders(<EventSubscriptions />);

    expect(await screen.findByText("bill.late")).toBeInTheDocument();
    expect(screen.getByText("my-agent")).toBeInTheDocument();
    expect(screen.getByText("account: assets.checking · withhold: amount")).toBeInTheDocument();
    expect(screen.getByText("failing: timeout")).toBeInTheDocument();
    expect(screen.getByLabelText("Event callback origins")).toHaveValue(
      "https://agent-gateway.example.com",
    );

    fireEvent.click(screen.getByRole("button", { name: "End" }));
    expect(confirm.mock.calls[0][0]).toMatch(/^End my-agent's subscription to bill\.late\?/);
    await waitFor(() => expect(remove).toHaveBeenCalled());
    expect(apiMock.DELETE).toHaveBeenCalledWith("/events/subscriptions/{subscription_id}", {
      params: { path: { subscription_id: SUBSCRIPTION.id } },
    });
  });

  it("shows a held subscription and the events it could not read (#757)", async () => {
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([
        {
          ...SUBSCRIPTION,
          last_error: null,
          held_since: "2026-11-28T12:00:00Z",
          events_unreadable: 2,
          events_skipped: 1,
        },
      ]),
      "GET /events/callback-requests": ok([]),
    });
    renderWithProviders(<EventSubscriptions />);

    expect(
      await screen.findByText(/^Held since .*Purser cannot read this subscription/),
    ).toBeInTheDocument();
    expect(screen.getByText("2 events cannot be read yet: retried for a day.")).toBeInTheDocument();
    expect(screen.getByText("1 event skipped: it could not be read.")).toBeInTheDocument();
    // An admin can still end it.
    expect(screen.getByRole("button", { name: "End" })).toBeEnabled();
  });

  it("says nothing more for a subscription Purser reads", async () => {
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([{ ...SUBSCRIPTION, last_error: null }]),
      "GET /events/callback-requests": ok([]),
    });
    renderWithProviders(<EventSubscriptions />);

    expect(await screen.findByText("bill.late")).toBeInTheDocument();
    expect(screen.queryByText(/Held since/)).not.toBeInTheDocument();
    expect(screen.queryByText(/could not be read|cannot be read/)).not.toBeInTheDocument();
  });

  it("saves the callback origins, empty meaning webhooks are off", async () => {
    const put = vi.fn(() => ok({}));
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([]),
      "GET /events/callback-requests": ok([]),
      "PUT /config": put,
    });
    renderWithProviders(<EventSubscriptions />);

    expect(await screen.findByText("No agent has a subscription.")).toBeInTheDocument();
    // Polling and what a delivery carries are the page's introduction (#1052);
    // the card says only what is its own.
    expect(screen.getByText(/only to an address you have allowed/)).toBeInTheDocument();
    expect(screen.queryByText(/poll/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/webhook/i)).not.toBeInTheDocument();
    expect(screen.getByText(/not\s+Purser's own address/)).toBeInTheDocument();
    const field = await screen.findByLabelText("Event callback origins");
    fireEvent.change(field, {
      target: { value: "https://agent-gateway.example.com\nhttps://192.168.1.30:8443" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save origins" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: {
          event_callback_origins: ["https://agent-gateway.example.com", "https://192.168.1.30:8443"],
        },
      }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
  });

  it("reads origins separated by commas or new lines", () => {
    expect(parseOrigins(" https://a.example.com,https://b.example.com\n\n")).toEqual([
      "https://a.example.com",
      "https://b.example.com",
    ]);
  });
});

const REQUEST = {
  id: "0d9c8b7a-6f5e-4d3c-8b2a-1f0e9d8c7b6a",
  origin: "https://agent-gateway.example.com",
  token_id: OWNER,
  token_name: "my-agent",
  status: "pending",
  asks: 3,
  first_asked_at: "2026-11-28T10:00:00Z",
  last_asked_at: "2026-11-29T09:00:00Z",
};

describe("Settings, events: receivers agents asked for (#781)", () => {
  it("shows a waiting request and allows it with one click", async () => {
    // The request is gone and the origin is on the list once it is allowed.
    let requests = [REQUEST];
    let origins: string[] = [];
    const approve = vi.fn(() => {
      requests = [];
      origins = [REQUEST.origin];
      return ok({ origin: REQUEST.origin, origins, added: true });
    });
    mockApi({
      "GET /config": () => ok(configOut({ event_callback_origins: origins })),
      "GET /events/subscriptions": ok([]),
      "GET /events/callback-requests": () => ok(requests),
      "POST /events/callback-requests/{request_id}/approve": approve,
    });
    const { user } = renderWithProviders(<EventSubscriptions />);

    const waiting = await screen.findByRole("region", { name: "Waiting for you" });
    expect(within(waiting).getByText("my-agent")).toBeInTheDocument();
    expect(within(waiting).getByText("https://agent-gateway.example.com")).toBeInTheDocument();
    expect(within(waiting).getByText(/3 times so far/)).toBeInTheDocument();
    // What allowing means, before the click (what an event carries is the page's introduction, #1052).
    expect(within(waiting).getByText(/Allow it\s+only if you recognise the address/)).toBeInTheDocument();
    expect(screen.getByLabelText("Event callback origins")).toHaveValue("");

    await user.click(
      screen.getByRole("button", { name: "Allow https://agent-gateway.example.com for my-agent" }),
    );
    expect(apiMock.POST).toHaveBeenCalledWith("/events/callback-requests/{request_id}/approve", {
      params: { path: { request_id: REQUEST.id } },
    });
    await waitFor(() =>
      expect(screen.getByLabelText("Event callback origins")).toHaveValue(REQUEST.origin),
    );
    expect(screen.queryByRole("region", { name: "Waiting for you" })).not.toBeInTheDocument();
  });

  it("dismisses a request, and keeps a dismissed one out of the way but allowable", async () => {
    let requests = [REQUEST];
    const dismiss = vi.fn(() => {
      requests = [{ ...REQUEST, status: "dismissed" }];
      return ok({ status: "dismissed" });
    });
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([]),
      "GET /events/callback-requests": () => ok(requests),
      "DELETE /events/callback-requests/{request_id}": dismiss,
    });
    const { user } = renderWithProviders(<EventSubscriptions />);

    await user.click(
      await screen.findByRole("button", { name: "Dismiss https://agent-gateway.example.com for my-agent" }),
    );
    expect(apiMock.DELETE).toHaveBeenCalledWith("/events/callback-requests/{request_id}", {
      params: { path: { request_id: REQUEST.id } },
    });
    expect(await screen.findByText("Dismissed (1)")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Waiting for you" })).not.toBeInTheDocument();
    // Changing one's mind: Allow is still there, Dismiss is not.
    expect(
      screen.getByRole("button", { name: "Allow https://agent-gateway.example.com for my-agent" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Dismiss / })).not.toBeInTheDocument();
  });

  it("shows nothing extra when no agent asked, and says how a request gets here", async () => {
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([]),
      "GET /events/callback-requests": ok([]),
    });
    renderWithProviders(<EventSubscriptions />);

    expect(await screen.findByText(/it appears under Waiting for you with an Allow button/)).toBeInTheDocument();
    expect(screen.queryByText("Waiting for you")).not.toBeInTheDocument();
    expect(screen.queryByText(/^Dismissed/)).not.toBeInTheDocument();
  });

  it("says why allowing failed and leaves the request in place", async () => {
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([]),
      "GET /events/callback-requests": ok([REQUEST]),
      "POST /events/callback-requests/{request_id}/approve": fail(404, "no callback request with that id"),
    });
    const { user } = renderWithProviders(<EventSubscriptions />);

    await user.click(await screen.findByRole("button", { name: /^Allow / }));
    expect(
      await screen.findByText("Could not allow it: no callback request with that id"),
    ).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Waiting for you" })).toBeInTheDocument();
  });
});

