/* Words for the values the API stores (issue #541).
 *
 * The API speaks in storage terms: account types ("credit_card"), rule kinds
 * ("transfer_link"), amount bases ("counterparty_balance") and ltree paths
 * ("expenses.dining.coffee"). People read names. Every page turns a stored
 * value into words through this one module, so a value reads the same
 * everywhere and a new one degrades to a readable fallback ("some_value" ->
 * "Some value") rather than to the raw string.
 *
 * Only the display changes: what a page SENDS to the API stays the stored
 * value. */

/** "credit_card" -> "Credit card"; "expenses" -> "Expenses". */
export function humanize(value: string): string {
  const words = value.replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim();
  return words ? capitalize(words) : value;
}

/** The text with its first letter upper-cased, the rest untouched. */
export const capitalize = (text: string) => (text ? text[0].toUpperCase() + text.slice(1) : text);

/** The label `map` gives `value`, else its humanized form. null/"" -> "—". */
export function labelFor(map: Record<string, string>, value: string | null | undefined): string {
  if (value == null || value === "") return "—";
  return map[value] ?? humanize(value);
}

/** Account types (DESIGN §3.1). */
export const ACCOUNT_TYPE_LABELS: Record<string, string> = {
  checking: "Checking",
  savings: "Savings",
  cash: "Cash",
  credit_card: "Credit card",
  brokerage: "Brokerage",
  property: "Asset",
  loan: "Loan",
  category_expense: "Expense category",
  category_income: "Income category",
  equity: "Equity",
};

export const accountTypeLabel = (type: string | null | undefined) =>
  labelFor(ACCOUNT_TYPE_LABELS, type);

/** How the Dashboard groups accounts (#593), the way personal-finance apps
 * do (Quicken's Banking / Investing / Property & Debt): everyday money first,
 * then long-term assets, then what is owed against them. Order is display
 * order. A type no group names falls into "Other" rather than vanishing. */
export const ACCOUNT_GROUPS = [
  { key: "banking", label: "Banking", types: ["checking", "savings", "cash"] },
  { key: "credit_cards", label: "Credit cards", types: ["credit_card"] },
  { key: "investments", label: "Investments", types: ["brokerage"] },
  { key: "property", label: "Property", types: ["property"] },
  { key: "loans", label: "Loans", types: ["loan"] },
] as const;

export type AccountGroupKey = (typeof ACCOUNT_GROUPS)[number]["key"] | "other";

export const OTHER_ACCOUNT_GROUP = { key: "other", label: "Other" } as const;

/** The group an account type belongs to. */
export function accountGroupOf(type: string): AccountGroupKey {
  return ACCOUNT_GROUPS.find((g) => (g.types as readonly string[]).includes(type))?.key ?? "other";
}

/** Rule kinds (DESIGN §3.1 rules.type). */
export const RULE_TYPE_LABELS: Record<string, string> = {
  categorize: "Categorize",
  rename: "Rename payee",
  transfer_link: "Link transfers",
};

/** Where a scheduled amount comes from (decision 80): the estimate bases a
 * schedule stores, plus the instance-only "override" and "statement". */
export const AMOUNT_BASIS_LABELS: Record<string, string> = {
  fixed: "fixed",
  last: "last amount",
  rolling_avg_3: "3-payment average",
  rolling_avg_12: "12-payment average",
  counterparty_balance: "current balance",
  override: "your amount",
  statement: "statement balance",
  // A card payment sized from its statement cycle (#674, decision 136).
  statement_close: "closed statement",
  cycle_projection: "next statement (projected)",
  statement_average: "average statement",
  same_cycle_last_year: "same statement last year",
};

export const amountBasisLabel = (basis: string | null | undefined) =>
  basis ? (AMOUNT_BASIS_LABELS[basis] ?? humanize(basis).toLowerCase()) : "—";

/** What happens when a scheduled transaction posts (schedules.auto_confirm,
 * #705). The stored autopost_policy is not enacted, so it is not offered. */
/** What a fixed amount posting at a new price does (schedules.on_price_change,
 * #715). */
export const PRICE_CHANGE_LABELS: Record<"alert" | "ask" | "ignore", string> = {
  alert: "Alert me",
  ask: "Ask me before confirming",
  ignore: "Don't tell me",
};

export const AUTO_CONFIRM_LABELS: Record<"ask" | "within" | "any", string> = {
  ask: "Ask me to confirm",
  within: "Confirm if the amount is close",
  any: "Confirm at any amount",
};

/** The last label of an ltree path, as words: the fallback name for a path
 * no list knows yet ("expenses.dining.coffee_shops" -> "Coffee shops"). */
export function pathLeafLabel(path: string): string {
  const leaf = path.split(".").filter(Boolean).pop() ?? path;
  return humanize(leaf);
}
