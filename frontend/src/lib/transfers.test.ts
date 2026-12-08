import { describe, expect, it } from "vitest";
import { namesFrom } from "./names";
import { acrossAccountsRow, transferSecondLine } from "./transfers";
import { accountOut } from "../test/fixtures";

const names = namesFrom([
  [
    accountOut({ id: "a-chk", name: "Checking", path: "assets.checking" }),
    accountOut({ id: "a-sav", name: "Savings", path: "assets.savings" }),
    accountOut({ id: "a-cc", name: "Example Card", path: "liabilities.card" }),
  ],
]);

const row = (over: Partial<Parameters<typeof acrossAccountsRow>[0]>) => ({
  amount: "-62.1800",
  is_transfer: false,
  transfer_account_path: null,
  split_account_path: null,
  ...over,
});

describe("acrossAccountsRow", () => {
  it("shows a transfer from its outgoing account: to the other account, money out", () => {
    // GET /transactions without account: the outgoing account's row, the size positive.
    expect(acrossAccountsRow(row({ is_transfer: true, transfer_account_path: "assets.savings", amount: "200.0000" }), names)).toEqual({
      amount: "-200.0000",
      direction: "debit",
      transfer: "Transfer to Savings",
    });
    expect(acrossAccountsRow(row({ is_transfer: true, transfer_account_path: "liabilities.card", amount: "350.00" }), names).transfer).toBe(
      "Transfer to Example Card",
    );
  });

  it("keeps an already negative transfer amount as it is", () => {
    expect(acrossAccountsRow(row({ is_transfer: true, transfer_account_path: "assets.savings", amount: "-200.00" }), names)).toEqual({
      amount: "-200.00",
      direction: "debit",
      transfer: "Transfer to Savings",
    });
  });

  it("keeps a split transfer's sign: it is seen through its own leg", () => {
    const split = row({
      is_transfer: true,
      transfer_account_path: "assets.checking",
      split_account_path: "assets.savings",
      amount: "75.00",
    });
    expect(acrossAccountsRow(split, names)).toEqual({ amount: "75.00", direction: "credit", transfer: "Transfer from Checking" });
  });

  it("leaves other rows alone", () => {
    expect(acrossAccountsRow(row({ amount: "2400.00" }), names)).toEqual({ amount: "2400.00", direction: "credit", transfer: null });
    expect(acrossAccountsRow(row({}), names)).toEqual({ amount: "-62.1800", direction: "debit", transfer: null });
    expect(acrossAccountsRow(row({ amount: null }), names)).toEqual({ amount: null, direction: "debit", transfer: null });
    // A transfer whose other account is unknown has no label to give.
    expect(acrossAccountsRow(row({ is_transfer: true, amount: "10.00" }), names).transfer).toBeNull();
  });

  it("does not turn a zero into minus zero", () => {
    expect(acrossAccountsRow(row({ is_transfer: true, transfer_account_path: "assets.savings", amount: "0.00" }), names).amount).toBe("0.00");
  });
});

describe("transferSecondLine (#1186)", () => {
  const under = (payee: string | null, description: string | null) =>
    transferSecondLine({ payee, description }, "Transfer to Savings");

  it("gives the payee and the description, each once", () => {
    expect(under("Example Bank", "ONLINE TRANSFER 4471")).toBe("Example Bank · ONLINE TRANSFER 4471");
    expect(under(null, "Monthly saving")).toBe("Monthly saving");
    expect(under("Monthly saving", "monthly saving")).toBe("Monthly saving");
  });

  it("leaves out the description Purser writes and text that repeats the name", () => {
    expect(under(null, "Transfer Checking -> Savings")).toBeNull();
    expect(under("Transfer to Savings", " transfer to savings ")).toBeNull();
    expect(under("Example Bank", "Transfer Checking -> Savings")).toBe("Example Bank");
    expect(under(null, null)).toBeNull();
    expect(under("", "")).toBeNull();
  });
});
