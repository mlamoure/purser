import { useState } from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { differenceBody, MatchDecision, NO_CHOICE } from "./MatchDecision";

type MatchOut = components["schemas"]["MatchOut"];

const MATCH = {
  id: "m-1",
  schedule_name: "Paycheck",
  expected_row_amount: "3100.0000",
  variance: "-6.4000",
  recorded_category: null,
  recorded_lines: [
    { target: "income.salary", amount: "3993.6000", difference: "-6.4000", scheduled_amount: "4000.0000" },
    { target: "expenses.taxes", amount: "-900.0000" },
  ],
  asks_first: false,
  difference_placement: {
    amount: "-6.4000", more: false, against: "scheduled", goes: "line", target: "income.salary",
    scheduled_amount: "4000.0000", new_amount: "3993.6000", can_change: true, can_keep: true,
  },
} as unknown as MatchOut;

const IN_BONUS = {
  ...MATCH,
  recorded_lines: [
    { target: "income.salary", amount: "4000.0000" },
    { target: "expenses.taxes", amount: "-900.0000" },
    { target: "income.bonus", amount: "-6.4000", difference: "-6.4000", scheduled_amount: null },
  ],
  difference_placement: {
    ...MATCH.difference_placement!, goes: "added", target: "income.bonus", scheduled_amount: null, new_amount: "-6.4000",
  },
};

function Harness({ match = MATCH }: { match?: MatchOut }) {
  const [choice, setChoice] = useState(NO_CHOICE);
  return (
    <>
      <MatchDecision
        match={match}
        amount="3093.6000"
        currency="USD"
        accountPath="assets.checking"
        choice={choice}
        onChoice={setChoice}
      />
      <pre data-testid="body">{JSON.stringify(differenceBody(choice))}</pre>
    </>
  );
}

const categories = {
  "GET /categories": ok([
    { path: "income.salary", name: "Salary" },
    { path: "income.bonus", name: "Bonus" },
    { path: "expenses.taxes", name: "Taxes" },
  ]),
  "GET /accounts": ok([]),
};

describe("MatchDecision (#1836)", () => {
  it("opens the unchanged lines behind their count", async () => {
    mockApi(categories);
    const { user } = renderWithProviders(<Harness />);
    const control = screen.getByRole("button", { name: "1 unchanged line" });
    expect(control).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Taxes")).not.toBeInTheDocument();
    await user.click(control);
    expect(control).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Taxes")).toBeInTheDocument();
  });

  it("puts this match's difference in another category, as the server previews it", async () => {
    mockApi({ ...categories, "GET /matching/{match_id}/preview": ok(IN_BONUS) });
    const { user } = renderWithProviders(<Harness />);
    expect(screen.getByTestId("body")).toHaveTextContent("{}");
    await user.click(screen.getByRole("button", { name: "Change" }));
    const keep = screen.getByRole("checkbox", { name: "Use this category from now on" });
    expect(keep).not.toBeChecked();
    expect(keep).toBeDisabled();
    await user.selectOptions(await screen.findByRole("combobox", { name: "Category for the difference" }), "income.bonus");
    expect(await screen.findByText(/Goes to: Bonus/)).toBeInTheDocument();
    expect(screen.getByTestId("changed-line")).toHaveTextContent("Bonus−$6.40Added");
    expect(apiMock.GET).toHaveBeenCalledWith("/matching/{match_id}/preview", {
      params: { path: { match_id: "m-1" }, query: { difference_category: "income.bonus" } },
    });
    // For this match alone, unless the person says so.
    expect(screen.getByTestId("body")).toHaveTextContent('{"difference_category":"income.bonus"}');
    await user.click(keep);
    expect(screen.getByTestId("body")).toHaveTextContent(
      '{"difference_category":"income.bonus","keep_for_schedule":true}',
    );
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByTestId("body")).toHaveTextContent("{}");
    expect(screen.getByText(/Goes to: Salary/)).toBeInTheDocument();
  });

  it("reads the preview again when the proposals are refreshed, and shows no old figures when it fails", async () => {
    mockApi({ ...categories, "GET /matching/{match_id}/preview": ok(IN_BONUS) });
    const { user, queryClient } = renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Change" }));
    const select = await screen.findByRole("combobox", { name: "Category for the difference" });
    await user.selectOptions(select, "income.bonus");
    expect(await screen.findByText(/Goes to: Bonus/)).toBeInTheDocument();
    const moved = { ...IN_BONUS, difference_placement: { ...IN_BONUS.difference_placement, amount: "-8.0000" } };
    mockApi({ ...categories, "GET /matching/{match_id}/preview": ok(moved) });
    await queryClient.invalidateQueries({ queryKey: ["proposed-matches"] });
    expect(await screen.findByText("$8.00 less than scheduled.")).toBeInTheDocument();
    mockApi({ ...categories, "GET /matching/{match_id}/preview": fail(422, "That category is closed") });
    await user.selectOptions(select, "expenses.taxes");
    expect(await screen.findByText("That category is closed")).toBeInTheDocument();
    expect(screen.queryByText(/less than scheduled/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("changed-line")).not.toBeInTheDocument();
  });

  it("offers no Change where the server takes none", () => {
    mockApi(categories);
    const single = {
      ...MATCH,
      recorded_category: "income.salary",
      recorded_lines: [],
      difference_placement: { ...MATCH.difference_placement!, goes: "category", can_change: false, can_keep: false },
    } as MatchOut;
    renderWithProviders(<Harness match={single} />);
    expect(screen.getByText("$6.40 less than scheduled.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
