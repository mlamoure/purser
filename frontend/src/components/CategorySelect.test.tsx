import { screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { mockApi, ok } from "../test/api";
import { accountOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import CategorySelect, { SECURITIES_TRADE_VALUE, groupCategories } from "./CategorySelect";

const category = (path: string, name: string) =>
  accountOut({ id: `c-${path}`, path, name, type: "category_expense", is_virtual: true });

const CATEGORIES = [
  category("expenses", "Expenses"),
  category("expenses.food", "Food & drink"),
  category("expenses.food.groceries", "Groceries"),
  category("expenses.food.restaurants", "Restaurants"),
  category("expenses.fitness", "Fitness"),
  category("income", "Income"),
  category("income.salary", "Salary & wages"),
];

const ACCOUNTS = [
  accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
  accountOut({ id: "a-2", name: "Rainy Day", path: "assets.savings", type: "savings" }),
];

function renderSelect(value: string, onChange = vi.fn(), direction?: "credit" | "debit") {
  mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok(ACCOUNTS) });
  const view = renderWithProviders(
    <CategorySelect
      value={value}
      currentAccountPath="assets.checking"
      direction={direction}
      onChange={onChange}
    />,
  );
  return { ...view, onChange };
}

describe("groupCategories (#541)", () => {
  it("puts each category with children at the head of its own group", () => {
    expect(groupCategories(CATEGORIES)).toEqual([
      { label: "Expenses", options: [{ path: "expenses", name: "Expenses" }, { path: "expenses.fitness", name: "Fitness" }] },
      {
        label: "Food & drink",
        options: [
          { path: "expenses.food", name: "Food & drink" },
          { path: "expenses.food.groceries", name: "Groceries" },
          { path: "expenses.food.restaurants", name: "Restaurants" },
        ],
      },
      { label: "Income", options: [{ path: "income", name: "Income" }, { path: "income.salary", name: "Salary & wages" }] },
    ]);
  });

  it("labels a deeper group with its ancestors below the root", () => {
    const groups = groupCategories([
      category("expenses", "Expenses"),
      category("expenses.home", "Home"),
      category("expenses.home.repairs", "Repairs"),
      category("expenses.home.repairs.roof", "Roof"),
    ]);
    expect(groups.map((g) => g.label)).toEqual(["Expenses", "Home", "Home › Repairs"]);
  });
});

describe("CategorySelect (#541)", () => {
  it("shows category names in groups and transfer targets by account name", async () => {
    renderSelect("expenses.food.groceries");
    const select = screen.getByRole("combobox", { name: "Category" });
    const food = await within(select).findByRole("group", { name: "Food & drink" });
    expect(within(food).getByRole("option", { name: "Groceries" })).toBeInTheDocument();
    const transfers = await within(select).findByRole("group", { name: "Transfers" });
    expect(await within(transfers).findByRole("option", { name: "Transfer to Rainy Day" })).toBeInTheDocument();
    // The register's own account is not a transfer target.
    expect(within(transfers).queryByRole("option", { name: "Transfer to Checking" })).not.toBeInTheDocument();
    expect(screen.queryByText(/expenses\./)).not.toBeInTheDocument();
    expect(screen.queryByText(/\[/)).not.toBeInTheDocument();
    expect(select).toHaveValue("expenses.food.groceries");
  });

  it("sends paths: a category path, or [path] for a transfer", async () => {
    const { user, onChange } = renderSelect("expenses.food.groceries");
    const select = screen.getByRole("combobox", { name: "Category" });
    await within(select).findByRole("option", { name: "Fitness" });
    await user.selectOptions(select, "Fitness");
    expect(onChange).toHaveBeenLastCalledWith("expenses.fitness");
    await within(select).findByRole("option", { name: "Transfer to Rainy Day" });
    await user.selectOptions(select, "Transfer to Rainy Day");
    expect(onChange).toHaveBeenLastCalledWith("[assets.savings]");
  });

  it("reads money in as a transfer from the other account (#589)", async () => {
    const { user, onChange } = renderSelect("expenses.food.groceries", vi.fn(), "credit");
    const select = screen.getByRole("combobox", { name: "Category" });
    const transfers = await within(select).findByRole("group", { name: "Transfers" });
    expect(await within(transfers).findByRole("option", { name: "Transfer from Rainy Day" })).toBeInTheDocument();
    expect(within(transfers).queryByRole("option", { name: "Transfer to Rainy Day" })).not.toBeInTheDocument();
    // The value sent is the same bracket path either way.
    await user.selectOptions(select, "Transfer from Rainy Day");
    expect(onChange).toHaveBeenLastCalledWith("[assets.savings]");
  });

  it("names an unlisted transfer target by direction too (#589)", async () => {
    renderSelect("[liabilities.old_card]", vi.fn(), "credit");
    const select = screen.getByRole("combobox", { name: "Category" });
    await within(select).findByRole("option", { name: "Groceries" });
    expect(within(select).getByRole("option", { name: "Transfer from Old card" })).toBeInTheDocument();
  });

  it("keeps a value neither list offers, named rather than raw", async () => {
    renderSelect("[liabilities.old_card]");
    const select = screen.getByRole("combobox", { name: "Category" });
    await within(select).findByRole("option", { name: "Groceries" });
    expect(within(select).getByRole("option", { name: "Transfer to Old card" })).toBeInTheDocument();
    expect(select).toHaveValue("[liabilities.old_card]");
  });
});

describe("CategorySelect: Securities trade (#591)", () => {
  it("offers Securities trade only when the register asks for it", async () => {
    mockApi({ "GET /categories": ok(CATEGORIES), "GET /accounts": ok(ACCOUNTS) });
    const onChange = vi.fn();
    const { user } = renderWithProviders(
      <CategorySelect
        value="expenses.fitness"
        currentAccountPath="assets.broker"
        onChange={onChange}
        securitiesTrade
      />,
    );
    const select = screen.getByRole("combobox", { name: "Category" });
    const group = await within(select).findByRole("group", { name: "Investments" });
    await user.selectOptions(select, within(group).getByRole("option", { name: "Securities trade" }));
    expect(onChange).toHaveBeenCalledWith(SECURITIES_TRADE_VALUE);
  });

  it("never lists it in a generic picker", async () => {
    renderSelect("expenses.fitness");
    const select = screen.getByRole("combobox", { name: "Category" });
    await within(select).findByRole("option", { name: "Fitness" });
    expect(within(select).queryByRole("option", { name: "Securities trade" })).not.toBeInTheDocument();
  });
});

describe("CategorySelect: categories only (#706)", () => {
  it("leaves out transfers, and reads no accounts, when transfers is off", async () => {
    // No GET /accounts route: a call to it would fail the test.
    mockApi({ "GET /categories": ok(CATEGORIES) });
    renderWithProviders(
      <CategorySelect value="" currentAccountPath="" onChange={vi.fn()} transfers={false} />,
    );
    const select = screen.getByRole("combobox", { name: "Category" });
    await within(select).findByRole("option", { name: "Groceries" });
    expect(within(select).queryByRole("group", { name: "Transfers" })).not.toBeInTheDocument();
  });
});
