import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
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
};

describe("Settings, event subscriptions (#721)", () => {
  it("lists the agents' subscriptions and ends one", async () => {
    const remove = vi.fn(() => ok({ status: "ended" }));
    mockApi({
      "GET /config": ok(configOut({ event_callback_origins: ["https://agent-gateway.example.com"] })),
      "GET /events/subscriptions": ok([SUBSCRIPTION]),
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

  it("saves the callback origins, empty meaning webhooks are off", async () => {
    const put = vi.fn(() => ok({}));
    mockApi({
      "GET /config": ok(configOut()),
      "GET /events/subscriptions": ok([]),
      "PUT /config": put,
    });
    renderWithProviders(<EventSubscriptions />);

    expect(await screen.findByText("No agent is subscribed to events.")).toBeInTheDocument();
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
