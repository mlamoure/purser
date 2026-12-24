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

/** An investment account's kind, group and tax type (decision 336). */
export const INVESTMENT_KIND_LABELS: Record<string, string> = {
  brokerage: "Brokerage",
  stock_plan: "Stock plan",
  traditional_ira: "Traditional IRA",
  roth_ira: "Roth IRA",
  "401k": "401(k) or 403(b)",
  roth_401k: "Roth 401(k)",
  hsa: "HSA",
  "529": "529 plan",
  other: "Other",
};

/** The sidebar's sub-headings under Investments, in display order (#1343). */
export const INVESTMENT_GROUP_LABELS = {
  brokerage: "Brokerage",
  retirement: "Retirement",
  other: "Other",
} as const;

export type InvestmentGroup = keyof typeof INVESTMENT_GROUP_LABELS;

export const INVESTMENT_GROUPS = Object.keys(INVESTMENT_GROUP_LABELS) as InvestmentGroup[];

export const TAX_TREATMENT_LABELS = {
  taxable: "Taxable",
  tax_deferred: "Tax-deferred",
  tax_free: "Tax-free",
} as const;

export type TaxTreatment = keyof typeof TAX_TREATMENT_LABELS;

/** The lots a sale that names none draws on (decision 370), in the order the
 * account options list them. */
export const LOT_METHOD_LABELS = {
  fifo: "First in",
  lifo: "Last in",
  hifo: "Highest cost",
} as const;

/** The asset classes (#1345, decision 348), in display order, and the
 * reads' ninth key for a holding whose mix Purser does not know. */
export const ASSET_CLASS_LABELS = {
  us_stocks: "US stocks",
  international_stocks: "International stocks",
  bonds: "Bonds",
  cash: "Cash",
  real_estate: "Real estate",
  commodities: "Commodities",
  crypto: "Crypto",
  other: "Other",
  unclassified: "Unclassified",
} as const;

export type AssetClass = keyof typeof ASSET_CLASS_LABELS;

/** The eight classes a mix is made of (the ninth, Unclassified, is never set). */
export const MIX_CLASSES = (Object.keys(ASSET_CLASS_LABELS) as AssetClass[]).filter((c) => c !== "unclassified") as
  Exclude<AssetClass, "unclassified">[];

export const assetClassLabel = (assetClass: string | null | undefined) => labelFor(ASSET_CLASS_LABELS, assetClass);

/** A class's colour, a CSS variable set for light and dark (index.css). */
export const assetClassColor = (assetClass: string) => `var(--asset-${assetClass.replace(/_/g, "-")})`;

export const investmentKindLabel =(kind: string | null | undefined) => labelFor(INVESTMENT_KIND_LABELS, kind);
export const investmentGroupLabel = (group: string | null | undefined) =>
  labelFor(INVESTMENT_GROUP_LABELS, group);
export const taxTreatmentLabel = (tax: string | null | undefined) => labelFor(TAX_TREATMENT_LABELS, tax);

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
  cycle_to_date: "cycle spending to date",
  cycle_projection: "next statement (projected)",
  statement_average: "average statement",
  same_cycle_last_year: "same statement last year",
};

export const amountBasisLabel = (basis: string | null | undefined) =>
  basis ? (AMOUNT_BASIS_LABELS[basis] ?? humanize(basis).toLowerCase()) : "—";

/** How far a bank row's amount may differ from a scheduled one for the
 * match to be certain (schedules.amount_match, #705, #1047). Whether a
 * certain match settles on its own is the household option's. */
export const AMOUNT_MATCH_LABELS: Record<"exact" | "within" | "any", string> = {
  exact: "Exact amount",
  within: "Within an amount or percent",
  any: "Any amount",
};

/** The last label of an ltree path, as words: the fallback name for a path
 * no list knows yet ("expenses.dining.coffee_shops" -> "Coffee shops"). */
export function pathLeafLabel(path: string): string {
  const leaf = path.split(".").filter(Boolean).pop() ?? path;
  return humanize(leaf);
}
