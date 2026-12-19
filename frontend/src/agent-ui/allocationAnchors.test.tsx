import { render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { targetElement, targetPath } from "./AgentChip";
import { Pickable } from "./Pickable";
import { allocationAnchor, assetMixChartAnchor, classifyItems } from "./allocationAnchors";
import { questionKey, startingQuestions } from "./types";

const button = document.createElement("button");

afterEach(() => vi.restoreAllMocks());

describe("the allocation kind (#1345)", () => {
  it("gives each unclassified fund its item, largest first, up to twenty", () => {
    const symbols = Array.from({ length: 20 }, (_, i) => `SYNU${i + 1}`);
    const items = classifyItems(symbols, { account: "a-1" }, "2026-06-30", button);
    expect(items).toHaveLength(20);
    expect(items[0]).toEqual({
      anchor: { kind: "allocation", view: "unclassified", account_id: "a-1", as_of: "2026-06-30", symbol: "SYNU1" },
      label: "SYNU1 (unclassified)",
      element: button,
    });
  });

  it("sends one anchor past twenty: the agent reads them twelve at a time", () => {
    const symbols = Array.from({ length: 21 }, (_, i) => `SYNU${i + 1}`);
    expect(classifyItems(symbols, { tax_treatment: "taxable" }, undefined, button)).toEqual([{
      anchor: { kind: "allocation", view: "unclassified", tax_treatment: "taxable" },
      label: "Unclassified holdings",
      element: button,
    }]);
  });

  it("serves an Allocation view its own starting questions, else the kind's", () => {
    const fund = allocationAnchor("unclassified", {}, undefined, { symbol: "SYNU1" });
    expect(questionKey(fund)).toBe("allocation.unclassified");
    const all = {
      allocation: { question: ["How has my mix changed over the last five years?"], change: ["Classify my unclassified holdings."] },
      "allocation.unclassified": { question: ["What is inside the unclassified part?"], change: ["Classify these from each fund's fact sheet."] },
    };
    expect(startingQuestions(all, { mode: "change", items: [{ anchor: fund, label: "SYNU1" }] }))
      .toEqual(["Classify these from each fund's fact sheet."]);
    expect(startingQuestions(all, { mode: "change", items: [{ anchor: allocationAnchor("location", {}), label: "Grid" }] }))
      .toEqual(["Classify my unclassified holdings."]);
  });

  it("opens a cited Allocation pick on the Allocation tab", async () => {
    const signal = new AbortController().signal;
    expect(await targetPath(allocationAnchor("mix", { group: "retirement" }), signal)).toBe("/investments?tab=allocation");
    expect(await targetPath(allocationAnchor("location", { account: "a-1" }), signal)).toBe("/accounts/a-1?tab=allocation");
    expect(await targetPath(assetMixChartAnchor({}, { start: "2026-01-01", end: "2026-06-30" }), signal))
      .toBe("/investments?tab=allocation");
  });

  it("finds a cited fund on the Unclassified card, which lists every one", () => {
    vi.spyOn(HTMLElement.prototype, "getClientRects").mockReturnValue([new DOMRect(0, 0, 10, 10)] as unknown as DOMRectList);
    const { getByText } = render(
      <>
        <Pickable anchor={allocationAnchor("mix", { group: "retirement" })} label="Asset mix"><div>Mix</div></Pickable>
        <Pickable anchor={allocationAnchor("unclassified", { group: "retirement" })} label="Unclassified"><div>Card</div></Pickable>
      </>,
    );
    const fund = allocationAnchor("unclassified", { group: "retirement" }, undefined, { symbol: "QUNC" });
    expect(targetElement(fund)).toBe(getByText("Card"));
    // Another scope's card is not it.
    expect(targetElement(allocationAnchor("unclassified", {}, undefined, { symbol: "QUNC" }))).toBeUndefined();
  });
});
