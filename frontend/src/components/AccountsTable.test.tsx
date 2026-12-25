import { describe, expect, it } from "vitest";
import { accountOut } from "../test/fixtures";
import { groupAccounts } from "./AccountsTable";

const at = "2026-12-24T12:00:00Z";
const names = (rows: { name: string }[]) => rows.map((a) => a.name);

describe("groupAccounts — favorites first (#1580, decision 428)", () => {
  it("puts a group's favorites first by name, whatever their case, and leaves the rest as they came", () => {
    const [banking, cards] = groupAccounts([
      accountOut({ name: "Zebra", balance: "1.10" }),
      accountOut({ name: "vacation", balance: "2.20", favorite_at: at }),
      accountOut({ name: "Main", balance: "3.30" }),
      accountOut({ name: "Bills", type: "savings", balance: "4.40", favorite_at: at }),
      accountOut({ name: "Wallet", type: "cash", balance: "5.50", favorite_at: "2026-01-01T00:00:00Z" }),
      accountOut({ name: "Travel Card", type: "credit_card" }),
      accountOut({ name: "Daily Card", type: "credit_card" }),
    ]);
    expect(names(banking.rows)).toEqual(["Bills", "vacation", "Wallet", "Zebra", "Main"]);
    expect(banking.subtotal).toBe("16.50");
    // No favorite: the API's order.
    expect(names(cards.rows)).toEqual(["Travel Card", "Daily Card"]);
  });

  it("orders each investment subgroup, never across them", () => {
    const account = (name: string, investment_group: "brokerage" | "retirement", favorite_at: string | null = null) =>
      accountOut({ name, type: "brokerage", investment_group, favorite_at });
    const [investments] = groupAccounts([
      account("Old IRA", "retirement"),
      account("Taxable", "brokerage"),
      account("New IRA", "retirement", at),
    ]);
    expect(investments.subgroups?.map((g) => [g.key, names(g.rows)])).toEqual([
      ["brokerage", ["Taxable"]],
      ["retirement", ["New IRA", "Old IRA"]],
    ]);
    expect(names(investments.rows)).toEqual(["Taxable", "New IRA", "Old IRA"]);
  });
});
