/* How a row reads in a list across every account (#826 follow-up).
 *
 * `GET /transactions` without `account` has no perspective account. A
 * transfer then comes back from its outgoing side: `account_path` is the
 * account the money left, `transfer_account_path` the account it went to,
 * and `amount` is the transfer's size as a POSITIVE number (see
 * `TransactionOut.from_model` in purser/api/transactions.py). Read naively,
 * that positive amount looks like money in, so "Checking to Savings, 200.00"
 * would show as "Transfer from Savings +$200.00".
 *
 * A split transfer is the exception: it is always seen through its own leg
 * (`split_account_path` set), so its amount is already signed for
 * `account_path` and keeps its sign.
 *
 * Every list read without `account` (the Overview's cards, the Transactions
 * page) shows its rows through `acrossAccountsRow`, so a transfer is listed
 * under its outgoing account, reads "Transfer to <incoming account>" and
 * shows its amount as money out of that account. The server's total of a
 * selection signs it the same way (purser/ledger/tx_totals.py;
 * tests/test_selection_totals.py repeats the rule): change them together.
 * That label is the row's
 * name (#1186); its payee or memo is the second line
 * (`transferSecondLine`). */

import type { components } from "../api/schema";
import { absMoney, moneySign, negateMoney } from "./money";
import { transferLabel, type MoneyDirection, type PathName } from "./names";

type TransactionOut = components["schemas"]["TransactionOut"];

/** What a transfer row says under its "Transfer to X" name (#1186): its
 * payee and its memo (decision 413), when they add something. Text that only
 * repeats the name is left out; null when nothing is left. The bank's text
 * is in the row's History, not here. */
export function transferSecondLine(
  t: Pick<TransactionOut, "payee" | "memo">,
  label: string,
): string | null {
  const said = new Set([label.trim().toLowerCase()]);
  const parts: string[] = [];
  for (const raw of [t.payee, t.memo]) {
    const text = raw?.trim();
    if (!text || said.has(text.toLowerCase())) continue;
    said.add(text.toLowerCase());
    parts.push(text);
  }
  return parts.length ? parts.join(" · ") : null;
}

/** What a row in a list across every account shows. */
export type AcrossAccountsRow = {
  /** The amount signed for `account_path`: negative is money out of it. */
  amount: string | null;
  /** Which way the money moves on `account_path`. */
  direction: MoneyDirection;
  /** "Transfer to <account>" / "Transfer from <account>" for a transfer
   * with a known other account; null for every other row. */
  transfer: string | null;
};

/** A row of a list read without `account`, signed for its `account_path`. */
export function acrossAccountsRow(
  t: Pick<TransactionOut, "amount" | "is_transfer" | "transfer_account_path" | "split_account_path">,
  names: PathName,
): AcrossAccountsRow {
  let amount = t.amount ?? null;
  const transferTo = t.is_transfer ? t.transfer_account_path : null;
  // The server's outgoing-side view: the amount is the size, money out.
  if (transferTo && !t.split_account_path && amount != null && moneySign(amount) > 0)
    amount = negateMoney(absMoney(amount));
  const direction: MoneyDirection = moneySign(amount) > 0 ? "credit" : "debit";
  return {
    amount,
    direction,
    transfer: transferTo ? transferLabel(names(transferTo), direction) : null,
  };
}
