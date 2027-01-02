import { describe, expect, it } from "vitest";
import { counts, previewAccount, previewResponse } from "../../test/fixtures";
import {
  BALANCE_ONLY,
  NO_CATEGORY,
  OWN_PATH,
  accountNeed,
  categoryChoice,
  categoryGroup,
  chooseCategory,
  detectKind,
  fileProblem,
  formatBytes,
  nothingNew,
  rowsToImport,
  sendTo,
  startingRequest,
  toSend,
  withSuggestedOptions,
  type FileCategory,
  type Preview,
  type Request,
} from "./model";

const category = (over: Partial<FileCategory> = {}): FileCategory => ({
  name: "Auto:Fuel",
  kind: null,
  entries: 2,
  total: "-18.0000",
  mapped: false,
  balance_only: false,
  resolves_to: [{ path: "expenses.auto.fuel", entries: 2, total: "-18.0000", exists: false }],
  suggested_path: null,
  existing_category: null,
  error: null,
  ...over,
});

const request = (over: Partial<Request> = {}): Request => ({
  account_map: {},
  category_map: {},
  account_options: {},
  balance_only_categories: [],
  ...over,
});

describe("detectKind", () => {
  it("knows Quicken's data file by its SQLite header, whatever its name", () => {
    expect(detectKind("data", "SQLite format 3\u0000")).toBe("quicken");
    expect(detectKind("export.csv", "SQLite format 3\u0000")).toBe("quicken");
  });
  it("goes by the name, then the text", () => {
    expect(detectKind("checking.QIF", "Date,Amount")).toBe("qif");
    expect(detectKind("activity.csv", "!Type:Bank")).toBe("csv");
    expect(detectKind("download", "!Type:Bank\n")).toBe("qif");
    expect(detectKind("download", "Date,Payee,Amount\n")).toBe("csv");
  });
});

describe("a file account sent somewhere else (#1700)", () => {
  const two = request({
    account_map: { Checking: "assets.checking", Card: "liabilities.card" },
    account_options: { Checking: { cutoff: "2026-03-03" }, Card: { cutoff: null, invert: true } },
  });
  const suggesting = (account_options: Request["account_options"]): Preview => ({
    ...previewResponse([]),
    suggested_request: { account_map: {}, category_map: {}, account_options },
  });

  it("drops that account's options only, and takes only that account's suggestion", () => {
    const moved = sendTo(two, "Checking", "assets.savings", false);
    expect(moved.account_map).toEqual({ Checking: "assets.savings", Card: "liabilities.card" });
    expect(moved.account_options).toEqual({ Card: { cutoff: null, invert: true } });
    const next = withSuggestedOptions(
      moved,
      suggesting({ Checking: { cutoff: "2026-05-01", invert: false }, Card: { cutoff: "2026-01-01", invert: false } }),
    );
    expect(next.account_options).toEqual({ Card: { cutoff: null, invert: true }, Checking: { cutoff: "2026-05-01" } });
  });

  it("is the same request when nothing more is suggested", () => {
    expect(withSuggestedOptions(two, suggesting({ Checking: { cutoff: "2026-01-01" } }))).toBe(two);
  });

  it("no target yet: the account leaves the map", () => {
    expect(sendTo(two, "Card", undefined, false).account_map).toEqual({ Checking: "assets.checking" });
  });

  it("a Quicken account keeps its uncleared rule but drops the old target's cutoff (#1729, #1748)", () => {
    const uncleared = { action: "post", days: 90 };
    const request = { ...two, account_options: { ...two.account_options, Checking: { cutoff: "2026-03-03", uncleared } } };
    const moved = sendTo(request, "Checking", "assets.savings", true);
    expect(moved.account_options).toEqual({ Checking: { uncleared }, Card: two.account_options.Card });
    expect(request.account_options.Checking.cutoff).toBe("2026-03-03");
  });
});

describe("fileProblem", () => {
  it("reads the Quicken preview's codes", () => {
    expect(fileProblem(422, { detail: { code: "damaged", message: "x" } }).title).toBe("The file is damaged");
    expect(fileProblem(422, { detail: { code: "not_a_database", message: "x" } }).title).toBe(
      "This is not a Quicken for Mac data file",
    );
    expect(fileProblem(503, { detail: "busy" }).title).toBe("Purser could not start reading the file");
  });
  it("rounds the body limit a 413 names, with advice for the file's type", () => {
    const quicken = fileProblem(413, { detail: "request body too large: the limit is 33554432 bytes" }, "quicken");
    expect(quicken.advice).toContain("The limit is 32 MB.");
    expect(quicken.advice).toContain("purser import-quicken");
    const csv = fileProblem(413, { detail: "request body too large: the limit is 33554432 bytes" }, "csv");
    expect(csv.advice).toContain("PURSER_MAX_REQUEST_BYTES");
    expect(csv.advice).not.toContain("import-quicken");
  });
  it("shows a parse error's own sentence", () => {
    expect(fileProblem(422, { detail: "QIF line 41: bad date" }).detail).toBe("QIF line 41: bad date");
  });
});

describe("formatBytes", () => {
  it("reads like a file browser", () => {
    expect(formatBytes(18 * 1024)).toBe("18 KB");
    expect(formatBytes(67_318_579)).toBe("64.2 MB");
  });
});

describe("categories", () => {
  it("places a category by the request: its own path, a category, No category, balance-only", () => {
    const c = category();
    expect(categoryChoice(c, request())).toBe(OWN_PATH);
    let r = chooseCategory(request(), c.name, "expenses.transportation.fuel");
    expect(r.category_map).toEqual({ "Auto:Fuel": "expenses.transportation.fuel" });
    r = chooseCategory(r, c.name, NO_CATEGORY);
    expect(r.category_map).toEqual({ "Auto:Fuel": null });
    expect(categoryChoice(c, r)).toBe(NO_CATEGORY);
    r = chooseCategory(r, c.name, BALANCE_ONLY);
    expect(r.category_map).toEqual({});
    expect(r.balance_only_categories).toEqual(["Auto:Fuel"]);
    r = chooseCategory(r, c.name, OWN_PATH);
    expect(r).toEqual(request());
  });

  it("groups a name that yields no path apart until the request places it", () => {
    const bad = category({ name: "???", resolves_to: [], error: "yields no path" });
    expect(categoryGroup(bad, request(), new Set())).toBe("unplaced");
    expect(categoryGroup(bad, request({ category_map: { "???": null } }), new Set())).toBe("matched");
    expect(categoryGroup(category(), request(), new Set())).toBe("new");
    const known = new Set(["expenses.transportation.fuel"]);
    expect(
      categoryGroup(category(), request({ category_map: { "Auto:Fuel": "expenses.transportation.fuel" } }), known),
    ).toBe("matched");
  });
});

describe("accounts", () => {
  it("needs the person for a match to confirm, an unknown type, a feed gap or a file with no account", () => {
    const base = previewAccount({ name: "Example Card", transactions: 3 }) as Preview["accounts"][number];
    expect(accountNeed(base)).toBeNull();
    expect(
      accountNeed({
        ...base,
        closed: true,
        existing_account: { id: "x", path: "liabilities.card", match: "name", closed: false, review: "closed in the file" },
      }),
    ).toContain("Same account?");
    expect(accountNeed({ ...base, suggested_type: null, quicken_type: "Asset" })).toContain("“Asset”");
    expect(accountNeed({ ...base, name: "__default__" })).toContain("names no account");
  });

  it("needs the person for an account the starting request left out, and words a QIF closed match", () => {
    const base = previewAccount({ name: "Joint-Checking", transactions: 2 }) as Preview["accounts"][number];
    expect(accountNeed(base, { "Joint-Checking": null })).toContain("another account of the file takes its suggested path");
    expect(accountNeed(base, { "Joint-Checking": { create: {} } })).toBeNull();
    // Left unmapped by the starting request: a name no path can be made from.
    expect(accountNeed(base, {})).toContain("No account path can be made");
    const qif = {
      ...base,
      existing_account: { id: "x", path: "liabilities.old_card", match: "name", closed: true, review: "is closed" },
    } as Preview["accounts"][number];
    expect(accountNeed(qif)).toContain("is closed and takes no new rows");
  });
});

describe("review", () => {
  it("counts the rows the commit books and says when nothing is new", () => {
    expect(rowsToImport(counts({ in_file: 214, skipped_cutoff: 3, would_import: 211 }))).toBe(211);
    const old = previewResponse([previewAccount({ counts: counts({ in_file: 3, skipped_dedup: 3 }) })]) as Preview;
    expect(nothingNew(old)).toBe(true);
    const fresh = {
      ...previewResponse([previewAccount({ counts: counts({ in_file: 3, would_import: 1, skipped_dedup: 2 }) })]),
      new_transactions: 1,
    } as Preview;
    expect(nothingNew(fresh)).toBe(false);
    // A promotion posts an earlier expected row: not "nothing new".
    const promoted = previewResponse([
      previewAccount({ counts: counts({ in_file: 3, promoted: 1, skipped_dedup: 2 }) }),
    ]) as Preview;
    expect(nothingNew(promoted)).toBe(false);
  });
});

describe("requests", () => {
  it("starts from the preview's suggestion", () => {
    const preview = {
      ...previewResponse([]),
      suggested_request: { account_map: { A: "assets.a" }, category_map: { X: null }, account_options: {} },
    } as Preview;
    expect(startingRequest(preview)).toEqual({
      account_map: { A: "assets.a" },
      category_map: { X: null },
      account_options: {},
      balance_only_categories: [],
    });
  });

  it("sends no investment half when every investment account is left out", () => {
    const preview = {
      ...previewResponse([{ ...previewAccount({ name: "Plan" }), investment: true } as never]),
    } as Preview;
    const investments = { security_map: {}, skip_providers: [] };
    expect(toSend(request({ account_map: { Plan: null }, investments }), preview).investments).toBeNull();
    expect(toSend(request({ account_map: { Plan: "assets.plan" }, investments }), preview).investments).toBe(
      investments,
    );
  });
});
