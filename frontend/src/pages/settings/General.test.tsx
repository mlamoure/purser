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
    expect(screen.getByLabelText("Matching")).toHaveValue("when_certain");
    expect(screen.getByLabelText("Grafana URL")).toHaveValue("");
    // The security and agent topics moved to their own sections (#542).
    expect(screen.queryByLabelText("Issuer URL")).not.toBeInTheDocument();
  });
});

describe("Settings, General: one matching option (#1047)", () => {
  it("shows the household option and saves the choice", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()), "PUT /config": ok(CONFIG) });
    const { user } = renderWithProviders(<General />);
    const select = await screen.findByLabelText("Matching");
    expect(select).toHaveValue("when_certain");
    await user.selectOptions(select, "recommend");
    const card = screen
      .getByRole("heading", { name: "When a bank transaction arrives for something Purser already recorded" })
      .closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { auto_match: "recommend", transfer_window_days: 5, entry_match_days: 5 },
      }),
    );
  });

  it("saves the transfer window beside it (#798)", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()), "PUT /config": ok(CONFIG) });
    const { user } = renderWithProviders(<General />);
    const days = await screen.findByLabelText("Transfer window");
    expect(days).toHaveValue("5");
    expect(within(days).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "same day",
      "up to 1 day apart",
      "up to 2 days apart",
      "up to 3 days apart",
      "up to 4 days apart",
      "up to 5 days apart",
      "up to 6 days apart",
      "up to 7 days apart",
    ]);
    await user.selectOptions(days, "3");
    const card = screen
      .getByRole("heading", { name: "When a bank transaction arrives for something Purser already recorded" })
      .closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { auto_match: "when_certain", transfer_window_days: 3, entry_match_days: 5 },
      }),
    );
  });

  it("saves the entry match window on the same card, a whole number of days from 0 to 14 (#1186)", async () => {
    mockApi({
      "GET /config": ok(configOut({ entry_match_days: 7 })),
      "GET /config/network": ok(networkOut()),
      "PUT /config": ok(CONFIG),
    });
    const { user } = renderWithProviders(<General />);
    const days = await screen.findByLabelText("Match a manual transaction to a bank transaction within (days)");
    expect(days).toHaveValue(7);
    // One sentence of visible help, which describes the field.
    expect(days).toHaveAccessibleDescription(
      "A manual transaction matches the only bank transaction on its account with exactly its amount inside this many days (0 to 14; 5 by default).",
    );
    const card = screen
      .getByRole("heading", { name: "When a bank transaction arrives for something Purser already recorded" })
      .closest("div")!;
    const save = within(card).getByRole("button", { name: "Save" });

    // Out of range, or not a number: nothing to save.
    await user.clear(days);
    expect(save).toBeDisabled();
    await user.type(days, "15");
    expect(days).toBeInvalid();
    expect(save).toBeDisabled();

    await user.clear(days);
    await user.type(days, "0");
    expect(save).toBeEnabled();
    await user.click(save);
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", {
        body: { auto_match: "when_certain", transfer_window_days: 5, entry_match_days: 0 },
      }),
    );
  });

  it("says a hand entry is matched by its amount inside the window, not its payee (#1186)", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<General />);
    await screen.findByLabelText("Matching");
    expect(screen.getByText(/for a\s+transaction you entered by hand, exactly its amount inside the days set below/)).toBeInTheDocument();
    expect(screen.queryByText(/entered by hand, the payee, the date and the exact amount/)).not.toBeInTheDocument();
  });
});

describe("Settings, General: no price-change settings (decision 197)", () => {
  it("has no Price changes card", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<General />);
    expect(await screen.findByLabelText("Matching")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Price changes" })).not.toBeInTheDocument();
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

describe("Settings, General: no split lines card (#1042)", () => {
  it("retired the attach-on-its-own setting: split entries are settled by a match or a merge", async () => {
    mockApi({ "GET /config": ok(CONFIG), "GET /config/network": ok(networkOut()) });
    renderWithProviders(<General />);
    await screen.findByLabelText("Household time zone");
    expect(screen.queryByRole("heading", { name: "Split lines" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("When a split line's row arrives")).not.toBeInTheDocument();
  });
});

describe("Settings, General: server updates", () => {
  it("saves the switch immediately and follows the saved setting", async () => {
    let enabled = true;
    mockApi({
      "GET /config": () => ok(configOut({ update_checks_enabled: enabled })),
      "GET /config/network": ok(networkOut()),
      "PUT /config": ({ body }) => {
        enabled = (body as { update_checks_enabled: boolean }).update_checks_enabled;
        return ok(configOut({ update_checks_enabled: enabled }));
      },
    });
    const { user } = renderWithProviders(<General />);
    const toggle = await screen.findByRole("switch", { name: "Check GitHub for new versions" });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { update_checks_enabled: false } });
    await waitFor(() => expect(toggle).not.toBeChecked());
  });

  it("shows a save error and keeps the current setting", async () => {
    mockApi({
      "GET /config": ok(CONFIG),
      "GET /config/network": ok(networkOut()),
      "PUT /config": fail(503, "Database unavailable"),
    });
    const { user } = renderWithProviders(<General />);
    const toggle = await screen.findByRole("switch", { name: "Check GitHub for new versions" });
    await user.click(toggle);
    expect(await screen.findByText("Database unavailable")).toBeVisible();
    expect(toggle).toBeChecked();
  });
});
