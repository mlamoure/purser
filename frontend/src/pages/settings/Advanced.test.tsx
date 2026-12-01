/** Settings, Advanced (#750): how far back uncategorized transactions count
 * toward the Needs attention number. */
import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { configOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import Advanced, { parseDays } from "./Advanced";

const LABEL = "Count uncategorized transactions from the last";
const saveDays = () => screen.getByRole("button", { name: "Save" });

describe("Settings, Advanced: the Needs attention window", () => {
  it("shows the effective number of days and says that only the count changes", async () => {
    mockApi({ "GET /config": ok(configOut({ attention_uncategorized_days: 45 })) });
    renderWithProviders(<Advanced />);
    expect(await screen.findByLabelText(LABEL)).toHaveValue(45);
    expect(screen.getByText(/Older ones stay listed under Uncategorized transactions; only the count changes/)).toBeInTheDocument();
  });

  it("saves the days and refreshes Needs attention's counts", async () => {
    mockApi({ "GET /config": ok(configOut()), "PUT /config": ok(configOut({ attention_uncategorized_days: 30 })) });
    const { user, queryClient } = renderWithProviders(<Advanced />);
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
    mockApi({ "GET /config": ok(configOut()) });
    const { user } = renderWithProviders(<Advanced />);
    const input = await screen.findByLabelText(LABEL);
    await user.clear(input);
    if (typed) await user.type(input, typed);
    expect(saveDays()).toBeDisabled();
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Enter a whole number of days from 1 to 3650.")).toBeInTheDocument();
    // PUT /config is unrouted: a call would fail the test.
  });

  it("shows the server's refusal", async () => {
    mockApi({ "GET /config": ok(configOut()), "PUT /config": fail(422, "attention_uncategorized_days: out of range") });
    const { user } = renderWithProviders(<Advanced />);
    await screen.findByLabelText(LABEL);
    await user.click(saveDays());
    expect(await screen.findByText(/out of range/)).toBeInTheDocument();
  });

  it("parses whole days in range only", () => {
    expect(parseDays("1")).toBe(1);
    expect(parseDays(" 3650 ")).toBe(3650);
    expect(parseDays("0")).toBeNull();
    expect(parseDays("3651")).toBeNull();
    expect(parseDays("-5")).toBeNull();
    expect(parseDays("7e1")).toBeNull();
  });
});
