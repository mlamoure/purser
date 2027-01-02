/* The Spending widget's plain bars (#1728): a tag is shown by the name the
 * person gave it, and what has no tag comes last. */

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { SpendingClassicResult } from "../lib/contracts";
import type { WidgetHost } from "../lib/host";
import { render } from "./view";

const host: WidgetHost = {
  demo: false,
  callTool: async () => null,
  readResource: async () => null,
  tellModel: () => {},
};

function result(groupBy: string, keys: string[], more: Partial<SpendingClassicResult> = {}): SpendingClassicResult {
  return {
    group_by: groupBy,
    filter: { start: null, end: null, category: null },
    grand_total: "300.00",
    truncated: false,
    rows: keys.map((key) => ({ key, total: "100.00", share_pct: 33, transactions: 1 })),
    ...more,
  };
}

/** The heading, then each row's name. */
const names = () => [
  document.querySelector("p")?.textContent,
  ...[...document.querySelectorAll("span:first-child")].map((el) => el.textContent),
];

describe("the spending widget", () => {
  beforeEach(() => {
    document.body.innerHTML = '<div id="root"></div>';
  });
  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("names a category by the last part of its path", () => {
    render(result("category", ["expenses.dining_out"], { filter: { start: null, end: null, category: null, tag: "lake house" } }), host);
    expect(names()).toEqual(["Spending by category · lake house", "Dining out"]);
  });

  it("shows tags as they are, then what has none", () => {
    render(result("tag", ["v2.launch", "work_trip"], { no_tag: { total: "100.00", share_pct: 33 } }), host);
    expect(names()).toEqual(["Spending by tag", "v2.launch", "work_trip", "No tag"]);
  });

  it("leaves out No tag when a tag covers everything", () => {
    render(result("tag", ["iPhone"], { no_tag: { total: "0.00", share_pct: 0 } }), host);
    expect(names()).toEqual(["Spending by tag", "iPhone"]);
  });

  it("shows payees as the bank spells them", () => {
    render(result("payee", ["amazon.example"]), host);
    expect(names()).toEqual(["Spending by payee", "amazon.example"]);
  });
});
