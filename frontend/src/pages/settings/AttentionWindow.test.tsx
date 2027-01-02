/** Settings, General: how far back uncategorized transactions count toward
 * the Needs attention number (#750; on General since #1066). */
import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { configOut, networkOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import AttentionWindowCard, { ScheduleWindowCard, parseDays } from "./AttentionWindow";
import General from "./General";

const LABEL = "Count uncategorized transactions from the last";
const saveDays = () => screen.getByRole("button", { name: "Save" });

describe("Settings, General: the Needs attention window", () => {
  it("shows the effective number of days and says that only the count changes", async () => {
    renderWithProviders(<AttentionWindowCard initial={configOut({ attention_uncategorized_days: 45 })} />);
    expect(await screen.findByLabelText(LABEL)).toHaveValue(45);
    expect(screen.getByText(/Find older ones in Transactions/)).toBeInTheDocument();
  });

  it("saves the days and refreshes Needs attention's counts", async () => {
    mockApi({ "PUT /config": ok(configOut({ attention_uncategorized_days: 30 })) });
    const { user, queryClient } = renderWithProviders(<AttentionWindowCard initial={configOut()} />);
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const input = await screen.findByLabelText(LABEL);
    await user.clear(input);
    await user.type(input, "30");
    await user.click(saveDays());
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { attention_uncategorized_days: 30 } }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["attention", "summary"] });
    // Editing again clears "Saved."
    await user.type(input, "5");
    expect(screen.queryByText("Saved.")).not.toBeInTheDocument();
  });

  it.each(["0", "3651", "1.5", ""])("refuses %j before sending it", async (typed) => {
    const { user } = renderWithProviders(<AttentionWindowCard initial={configOut()} />);
    const input = await screen.findByLabelText(LABEL);
    await user.clear(input);
    if (typed) await user.type(input, typed);
    expect(saveDays()).toBeDisabled();
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Enter a whole number of days from 1 to 3650.")).toBeInTheDocument();
    // PUT /config is unrouted: a call would fail the test.
  });

  it("shows the server's refusal", async () => {
    mockApi({ "PUT /config": fail(422, "attention_uncategorized_days: out of range") });
    const { user } = renderWithProviders(<AttentionWindowCard initial={configOut()} />);
    await screen.findByLabelText(LABEL);
    await user.click(saveDays());
    expect(await screen.findByText(/out of range/)).toBeInTheDocument();
  });

  it("sits on General after the matching option and before Scheduled transactions, and saves from there", async () => {
    mockApi({
      "GET /config": ok(configOut()),
      "GET /config/network": ok(networkOut()),
      "PUT /config": ok(configOut({ attention_uncategorized_days: 30 })),
    });
    const { user } = renderWithProviders(<General />);
    const input = await screen.findByLabelText(LABEL);
    const headings = screen.getAllByRole("heading").map((h) => h.textContent);
    const at = headings.indexOf("Needs attention");
    expect(headings.slice(at - 1, at + 2)).toEqual([
      "When a bank transaction arrives for something Purser already recorded",
      "Needs attention",
      "Scheduled transactions",
    ]);
    await user.clear(input);
    await user.type(input, "30");
    const card = screen.getByRole("heading", { name: "Needs attention" }).closest("div")!;
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { attention_uncategorized_days: 30 } }),
    );
  });

  it("parses whole days in range only", () => {
    expect(parseDays("1", 1, 3650)).toBe(1);
    expect(parseDays(" 3650 ", 1, 3650)).toBe(3650);
    expect(parseDays("0", 1, 3650)).toBeNull();
    expect(parseDays("3651", 1, 3650)).toBeNull();
    expect(parseDays("-5", 1, 3650)).toBeNull();
    expect(parseDays("7e1", 1, 3650)).toBeNull();
  });
});

describe("Settings, General: how far ahead scheduled transactions are created (#1674)", () => {
  const WINDOW = "Create scheduled transactions for the next";

  it("saves the days and refreshes every page that lists them", async () => {
    mockApi({ "PUT /config": ok(configOut({ schedule_materialize_days: 90 })) });
    const { user, queryClient } = renderWithProviders(<ScheduleWindowCard initial={configOut()} />);
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const input = await screen.findByLabelText(WINDOW);
    expect(input).toHaveValue(60);
    await user.clear(input);
    await user.type(input, "90");
    await user.click(saveDays());
    await waitFor(() =>
      expect(apiMock.PUT).toHaveBeenCalledWith("/config", { body: { schedule_materialize_days: 90 } }),
    );
    expect(await screen.findByText("Saved.")).toBeInTheDocument();
    expect(invalidate).toHaveBeenCalledWith();
  });

  it.each(["29", "366"])("refuses %j before sending it", async (typed) => {
    const { user } = renderWithProviders(<ScheduleWindowCard initial={configOut()} />);
    const input = await screen.findByLabelText(WINDOW);
    await user.clear(input);
    await user.type(input, typed);
    expect(saveDays()).toBeDisabled();
    expect(screen.getByText("Enter a whole number of days from 30 to 365.")).toBeInTheDocument();
  });
});
