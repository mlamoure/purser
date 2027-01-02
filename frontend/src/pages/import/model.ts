/* The Import page's model (issues #820 and #842 item 4, decision 204): the
 * types the three previews share, and the pure helpers that read them. No
 * React and no I/O, so all of it is unit-tested directly (model.test.ts).
 *
 * Every default the page shows comes from the preview's `suggested_request`
 * (the same request `purser import-quicken --write-request` writes and an
 * agent starts from); the helpers here only group and count what the API
 * returned. */

import type { components } from "../../api/schema";

type Schemas = components["schemas"];

export type AccountOut = Schemas["AccountOut"];
export type Counts = Schemas["ImportCounts"];
export type PreviewAccount = Schemas["ImportPreviewAccount"];
export type QuickenAccount = Schemas["QuickenPreviewAccount"];
export type FileCategory = Schemas["ImportCategory"];
export type InvestmentAccount = Schemas["InvestmentFileAccount"];

/** Every preview, the three file types alike; the Quicken-only parts are
 * optional here and read only for a Quicken file. */
export type Preview = Omit<Schemas["ImportPreviewResponse"], "accounts" | "suggested_request"> & {
  accounts: (PreviewAccount & Partial<QuickenAccount>)[];
  suggested_request?: unknown;
  file?: Schemas["QuickenFileSummary"];
  overlaps?: Schemas["ImportOverlap"][];
  investments?: Schemas["InvestmentPreviewResponse"] | null;
};

export type Result = Schemas["ImportResult"] &
  Partial<Omit<Schemas["QuickenImportResult"], keyof Schemas["ImportResult"]>>;

export type Kind = "qif" | "csv" | "quicken";

/** A file account's target: an account (id or path), one to create, or
 * null (left out). */
export type Target = string | { create: { name?: string | null; type?: string | null; path?: string | null } } | null;

export type AccountOption = {
  cutoff?: string | null;
  invert?: boolean;
  uncleared?: { action: string; before?: string | null; days?: number | null } | null;
  left_out_category?: string | null;
};

/** The mapping half of an import request, as the page edits it. For a QIF
 * or CSV file the content travels beside it; for a Quicken file the file. */
export type Request = {
  account_map: Record<string, Target>;
  category_map: Record<string, string | null>;
  account_options: Record<string, AccountOption>;
  balance_only_categories?: string[] | null;
  close_closed?: boolean;
  uncleared_older_than?: { action: string; before?: string | null; days?: number | null } | null;
  investments?: {
    security_map: Record<string, string>;
    skip_providers: string[];
    [key: string]: unknown;
  } | null;
  [key: string]: unknown;
};

/** One account's options with only what they say: no key for a null or a
 * false. So a cutoff or flip key that is there was suggested or set by the
 * person, and its control stays on the page after they clear it. */
const said = (option: AccountOption): AccountOption =>
  Object.fromEntries(Object.entries(option).filter(([, value]) => value !== null && value !== false));

/** The request a preview suggests, ready to edit. */
export function startingRequest(preview: Preview): Request {
  const s = (preview.suggested_request ?? {}) as Partial<Request>;
  return {
    ...s,
    account_map: { ...(s.account_map ?? {}) },
    category_map: { ...(s.category_map ?? {}) },
    account_options: Object.fromEntries(
      Object.entries(s.account_options ?? {}).map(([name, option]) => [name, said(option)]),
    ),
    balance_only_categories: [...(s.balance_only_categories ?? [])],
  };
}

/** The request with the options its preview suggests for the accounts it
 * says nothing of: those whose target the person has just picked or changed
 * (`sendTo` drops the old target's options). What the request already says
 * of an account, the person's own edit included, stays. The same request
 * when the preview suggests nothing more. */
export function withSuggestedOptions(request: Request, preview: Preview): Request {
  const suggested = startingRequest(preview).account_options;
  const more = Object.entries(suggested).filter(([name]) => !(name in request.account_options));
  if (more.length === 0) return request;
  return { ...request, account_options: { ...request.account_options, ...Object.fromEntries(more) } };
}

/** Quicken's mapped row carries the new target's date even when an
 * uncleared rule prevents a suggestion in account_options (#1748).
 * A cutoff cleared by hand is explicitly null and stays cleared. */
export function withQuickenCutoffs(request: Request, preview: Preview): Request {
  let next = request;
  for (const { name, default_cutoff } of registerAccounts(preview)) {
    const option = request.account_options[name];
    if (!default_cutoff || !request.account_map[name] || option?.cutoff !== undefined) continue;
    if (next === request) next = { ...request, account_options: { ...request.account_options } };
    next.account_options[name] = { ...option, cutoff: default_cutoff };
  }
  return next;
}

/** Cutoffs belong to the target. Quicken's rule for old uncleared rows
 * belongs to the file account and follows it to another target. */
export function sendTo(request: Request, name: string, target: Target | undefined, quicken: boolean): Request {
  const account_map = { ...request.account_map };
  const account_options = { ...request.account_options };
  if (quicken && account_options[name]) {
    account_options[name] = { ...account_options[name] };
    delete account_options[name].cutoff;
  } else delete account_options[name];
  if (target === undefined) delete account_map[name];
  else account_map[name] = target;
  return { ...request, account_map, account_options };
}

/** The file account a bank's own QIF or CSV export has: it names none. */
export const DEFAULT_ACCOUNT = "__default__";

export const ASSET_TYPES = ["checking", "savings", "cash", "brokerage", "property"];
export const LIABILITY_TYPES = ["credit_card", "loan"];
export const ALL_TYPES = [...ASSET_TYPES, ...LIABILITY_TYPES];

/** Class list for the flow's native selects (matches the Input primitive). */
export const selectClass =
  "h-8 w-full rounded-md border border-border bg-card px-2 text-sm shadow-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

// ---------------------------------------------------------------------------
// The file
// ---------------------------------------------------------------------------

const SQLITE_HEADER = "SQLite format 3\u0000";

/** What a file is, from its first bytes and its name: Quicken's `data` is
 * SQLite and has no extension; a `.qif` or `.csv` name decides; otherwise
 * QIF starts with a `!` header line and CSV has a comma in its first line. */
export function detectKind(name: string, head: string): Kind {
  if (head.startsWith(SQLITE_HEADER)) return "quicken";
  const lower = name.toLowerCase();
  if (lower.endsWith(".qif")) return "qif";
  if (lower.endsWith(".csv")) return "csv";
  return sniffText(head);
}

/** Pasted text: QIF starts with `!`; a comma in the first line is CSV. */
export function sniffText(text: string): "qif" | "csv" {
  const trimmed = text.trimStart();
  if (trimmed.startsWith("!")) return "qif";
  const firstLine = trimmed.split(/\r?\n/, 1)[0] ?? "";
  return firstLine.includes(",") ? "csv" : "qif";
}

/** A size as a person reads it: "18 KB", "64.2 MB", "1.3 GB". */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value >= 100 || unit === 0 ? Math.round(value) : Math.round(value * 10) / 10} ${units[unit]}`;
}

export type FileProblem = { title: string; advice: string; detail?: string };

/** What a refused file means, from the answer's status and `detail.code`
 * (the Quicken preview's codes; 503 `unavailable`; 413 from the body
 * limit; a QIF or CSV parse error's own sentence). */
export function fileProblem(status: number, error: unknown, kind: Kind = "quicken"): FileProblem {
  const detail = (error as { detail?: unknown } | null)?.detail;
  const code = typeof detail === "object" && detail !== null ? (detail as { code?: string }).code : undefined;
  const message =
    typeof detail === "string"
      ? detail
      : typeof detail === "object" && detail !== null
        ? String((detail as { message?: unknown }).message ?? "")
        : "";
  if (status === 413) {
    const limit = /limit is (\d+) bytes/.exec(message);
    const size = limit ? `The limit is ${formatBytes(Number(limit[1]))}. ` : "";
    return {
      title: "This file is larger than this Purser accepts",
      advice:
        kind === "quicken"
          ? `${size}Import it on the machine Purser runs on with purser import-quicken, or ask whoever runs Purser to raise PURSER_QUICKEN_MAX_FILE_BYTES.`
          : `${size}Export a shorter range of dates or one account at a time, or ask whoever runs Purser to raise PURSER_MAX_REQUEST_BYTES.`,
    };
  }
  switch (code ?? (status === 503 ? "unavailable" : undefined)) {
    case "in_use":
      return {
        title: "Quicken still has this file open",
        advice:
          "Purser reads a file only when Quicken has finished writing it. Quit Quicken, copy the .quicken file again, and drop its data file here.",
        detail: message,
      };
    case "not_quicken":
    case "not_a_database":
      return {
        title: "This is not a Quicken for Mac data file",
        advice: "Choose the file named data inside the .quicken package, or a QIF or CSV file.",
        detail: message,
      };
    case "unsupported_schema":
      return {
        title: "This Quicken version's file is not one Purser can read yet",
        advice: "",
        detail: message,
      };
    case "damaged":
      return {
        title: "The file is damaged",
        advice: "Open it in Quicken, use File › Validate, quit, and try again.",
        detail: message,
      };
    case "too_large":
      return {
        title: "Reading this file needs more memory or time than this Purser allows",
        advice: "Import it with purser import-quicken on the machine Purser runs on.",
        detail: message,
      };
    case "unavailable":
      return { title: "Purser could not start reading the file", advice: "Try again in a minute." };
    default:
      return { title: "This file cannot be imported as it is", advice: "", detail: message || "request failed" };
  }
}

// ---------------------------------------------------------------------------
// Accounts
// ---------------------------------------------------------------------------

export type AccountGroup = "needs" | "create" | "matched" | "out";

/** Why a file account needs the person, or null: what the starting
 * request could not settle. A match to confirm (one closed, the other
 * open), a Quicken type Purser does not know, a feed account whose cutoff
 * leaves money out, or a file that names no account. The row stays under
 * "Needs you" after the person chooses, so the choice can be seen. */
export function accountNeed(
  account: Preview["accounts"][number],
  suggestedMap?: Record<string, Target>,
): string | null {
  const suggested = suggestedMap?.[account.name];
  const existing = account.existing_account;
  if (existing?.review) {
    // A closed Purser account with rows to write: the person decides.
    if (existing.closed)
      return `A Purser account named alike, ${existing.path}, is closed and takes no new rows. Reopen it to import into it, create another account, or leave this one out.`;
    return `A Purser account named alike, ${existing.path}, is ${existing.closed ? "closed" : "open"}; this one is ${
      account.closed ? "closed" : "open"
    }. Same account?`;
  }
  if (account.suggested_type === null && account.transactions > 0 && !account.existing_account)
    return `Quicken's type “${account.quicken_type}” has no Purser match. Choose a type, or leave it out.`;
  if (account.name === DEFAULT_ACCOUNT) return "The file names no account. Choose where its rows go.";
  if (suggested === null && account.transactions > 0 && !account.investment)
    return "Left out for now: another account of the file takes its suggested path. Choose where it goes.";
  if (
    suggestedMap &&
    !(account.name in suggestedMap) &&
    account.transactions > 0 &&
    !account.investment &&
    !account.transfers_only
  )
    return "No account path can be made from its name. Choose an account, or leave it out.";
  const check = account.cutoff_check;
  if (check && check.file_balance !== check.ledger_balance) return "cutoff";
  return null;
}

/** A target the commit cannot take yet: an account with rows of its own and
 * nothing chosen (a file that names no account, a name no path can be made
 * from, a closed match with rows to write). Import waits for it. */
export const unresolved = (account: Preview["accounts"][number], target: Target | undefined) =>
  target === undefined && account.transactions > 0 && !account.investment && !account.transfers_only;

export const isCreate = (target: Target | undefined): target is { create: Record<string, string | null | undefined> } =>
  typeof target === "object" && target !== null;

export function accountGroup(
  account: Preview["accounts"][number],
  target: Target | undefined,
  suggestedMap?: Record<string, Target>,
): AccountGroup {
  if (accountNeed(account, suggestedMap)) return "needs";
  if (target === null || target === undefined) return "out";
  if (isCreate(target)) return "create";
  return "matched";
}

/** The accounts the Accounts step lists: every register account (a Quicken
 * file's investment accounts are the Investments step's). */
export const registerAccounts = (preview: Preview) =>
  preview.accounts.filter((a) => !a.investment);

// ---------------------------------------------------------------------------
// Categories
// ---------------------------------------------------------------------------

export const NO_CATEGORY = "__none__";
export const BALANCE_ONLY = "__balance__";
export const OWN_PATH = "__own__";

/** The value a category's "Goes to" select shows for the request. */
export function categoryChoice(category: FileCategory, request: Request): string {
  if ((request.balance_only_categories ?? []).includes(category.name)) return BALANCE_ONLY;
  if (category.name in request.category_map) {
    const mapped = request.category_map[category.name];
    return mapped === null ? NO_CATEGORY : mapped;
  }
  return OWN_PATH;
}

/** The request with one category sent somewhere else. */
export function chooseCategory(request: Request, name: string, value: string): Request {
  const category_map = { ...request.category_map };
  const balance = (request.balance_only_categories ?? []).filter((n) => n !== name);
  delete category_map[name];
  if (value === NO_CATEGORY) category_map[name] = null;
  else if (value === BALANCE_ONLY) balance.push(name);
  else if (value !== OWN_PATH) category_map[name] = value;
  return { ...request, category_map, balance_only_categories: balance };
}

export type CategoryGroup = "unplaced" | "new" | "matched";

/** Where a category's row sits: "can't be placed" (its name yields no path
 * and the request does not place it: the commit would refuse the import),
 * "will be created", or "goes to a category you have". */
export function categoryGroup(category: FileCategory, request: Request, known: Set<string>): CategoryGroup {
  const choice = categoryChoice(category, request);
  if (choice === OWN_PATH) {
    if (category.error) return "unplaced";
    return category.resolves_to.every((t) => t.exists) ? "matched" : "new";
  }
  if (choice === NO_CATEGORY || choice === BALANCE_ONLY) return "matched";
  return known.has(choice) ? "matched" : "new";
}

// ---------------------------------------------------------------------------
// Review
// ---------------------------------------------------------------------------

const SKIPPED: (keyof Counts)[] = [
  "skipped_dedup",
  "skipped_cutoff",
  "skipped_unmapped",
  "skipped_zero_amount",
  "skipped_scheduled",
  "skipped_investment",
  "skipped_old_uncleared",
];

/** The file's rows the commit books, per account: every row of the file
 * less those it skips, whatever the reason. */
export const rowsToImport = (c: Counts) =>
  c.in_file - SKIPPED.reduce((n, key) => n + (c[key] as number), 0);

/** One count summed over the accounts the request imports. */
export function total(preview: Preview, key: keyof Counts | ((c: Counts) => number)): number {
  return preview.accounts.reduce(
    (n, a) => n + (typeof key === "function" ? key(a.counts) : (a.counts[key] as number)),
    0,
  );
}

/** True when the file adds nothing: every row is already in Purser. */
export function nothingNew(preview: Preview): boolean {
  return (
    preview.new_transactions === 0 && total(preview, "promoted") === 0 && total(preview, "skipped_dedup") > 0
  );
}

/** The number of Purser accounts the request imports into, and how many it
 * creates. */
export function accountTally(request: Request): { into: number; created: number } {
  const targets = Object.values(request.account_map).filter((t) => t !== null);
  return { into: targets.length, created: targets.filter(isCreate).length };
}


// Logical CSV columns the mapping sub-form collects when auto-detect fails.
// `cleared` (blank = uncleared) and `scheduled` (Quicken reminders) per #249.
export const REQUIRED_COLUMNS = ["date", "amount", "payee"] as const;
export const OPTIONAL_COLUMNS = ["memo", "category", "account", "cleared", "scheduled"] as const;
export type ColumnField = (typeof REQUIRED_COLUMNS)[number] | (typeof OPTIONAL_COLUMNS)[number];

/** The request as it is sent: no investment half when no investment
 * account is mapped (the half refuses a request that names none). */
export function toSend(request: Request, preview: Preview | null): Request {
  if (!request.investments || !preview) return request;
  const mapped = preview.accounts.some(
    (a) => a.investment && request.account_map[a.name] !== null && request.account_map[a.name] !== undefined,
  );
  return mapped ? request : { ...request, investments: null };
}
