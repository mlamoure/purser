import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { configOut, networkOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import General from "./General";

const CONFIG = configOut();

describe("Settings, General: household time zone (#471)", () => {
  it("shows the effective zone and saves a new one", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()), "PUT /config": ok(CONFIG) });
    const { user } = renderWithProviders(<General />);
    const input = await screen.findByLabelText("Household time zone");
    expect(input).toHaveValue("UTC");
    await user.clear(input);
    await user.type(input, "America/New_York");
    const card = screen.getByRole("heading", { name: "Time zone" }).closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { timezone: "America/New_York" },
      }),
    );
  });

  it("shows the server's refusal of an unknown zone", async () => {
    mockApi({
      "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()),
      "PUT /config": fail(422, "timezone: must be an IANA time zone name"),
    });
    const { user } = renderWithProviders(<General />);
    const input = await screen.findByLabelText("Household time zone");
    await user.clear(input);
    await user.type(input, "Mars/Olympus_Mons");
    const card = screen.getByRole("heading", { name: "Time zone" }).closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    expect(await within(card).findByText(/IANA time zone/)).toBeInTheDocument();
  });
});


describe("Settings, General: labelled fields (#538)", () => {
  it("associates every visible field with its label", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<General />);

    expect(await screen.findByLabelText("Household time zone")).toHaveValue("UTC");
    expect(screen.getByLabelText("Auto-link strong pairs")).toHaveValue("on");
    expect(screen.getByLabelText("Grafana URL")).toHaveValue("");
    // The security and agent topics moved to their own sections (#542).
    expect(screen.queryByLabelText("Issuer URL")).not.toBeInTheDocument();
  });
});

describe("Settings, General: price changes (#715)", () => {
  it("shows the thresholds and saves them", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()), "PUT /config": ok(CONFIG) });
    const { user } = renderWithProviders(<General />);
    const amount = await screen.findByLabelText("Smallest change");
    expect(amount).toHaveValue("1.00");
    expect(screen.getByLabelText("or percent")).toHaveValue("2");
    expect(screen.getByLabelText("Charges at the new price before alerting")).toHaveValue("2");
    expect(screen.getByLabelText("New schedules")).toHaveValue("alert");
    await user.clear(amount);
    await user.type(amount, "0.50");
    await user.selectOptions(screen.getByLabelText("Charges at the new price before alerting"), "1");
    const card = screen.getByRole("heading", { name: "Price changes" }).closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: {
          price_change_min_amount: "0.50",
          price_change_min_percent: "2",
          price_change_confirm_after: 1,
          price_change_default: "alert",
        },
      }),
    );
  });
});

describe("Settings, General: how Purser is reached comes first (#771)", () => {
  it("shows the card above the household's settings, and still shows it when they fail to load", async () => {
    mockApi({ "GET /config": fail(500, "database unavailable"), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<General />);

    expect(await screen.findByText("this machine only")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "How Purser is reached" })).toBeInTheDocument();
    expect(await screen.findByText("Could not load settings: database unavailable")).toBeInTheDocument();
  });

  it("puts it before the time zone", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<General />);

    await screen.findByLabelText("Household time zone");
    const headings = screen.getAllByRole("heading").map((h) => h.textContent);
    expect(headings.slice(0, 2)).toEqual(["How Purser is reached", "Time zone"]);
  });
});

describe("Settings, General: split lines (#627)", () => {
  it("asks by default and saves attaching on its own", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()), "PUT /config": ok(CONFIG) });
    const { user } = renderWithProviders(<General />);
    const select = await screen.findByLabelText("When a split line's row arrives");
    expect(select).toHaveValue("off");
    expect(within(select).getByRole("option", { name: "Ask me to attach (recommended)" })).toBeInTheDocument();
    await user.selectOptions(select, "on");
    const card = screen.getByRole("heading", { name: "Split lines" }).closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { split_backing_auto_attach: true } }),
    );
  });
});
