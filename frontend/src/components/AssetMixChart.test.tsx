import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { allocationHistoryOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { AssetMixChart } from "./AssetMixChart";

const draw = (data = allocationHistoryOut()) =>
  renderWithProviders(<AssetMixChart data={data} label="Share of each asset class over the period" />);

/** The classes drawn, bottom band first. */
const bands = () => [...document.querySelectorAll<SVGPathElement>("path[data-class]")].map((p) => p.dataset.class);

describe("AssetMixChart (#1345)", () => {
  it("stacks each class that is ever positive, in class order, and leaves negative cash undrawn", () => {
    draw();
    expect(screen.getByRole("img", { name: "Share of each asset class over the period" })).toBeInTheDocument();
    // Cash is positive on the first days, so it has a band; on the last day
    // it has no bar_share, so its band closes to nothing there.
    expect(bands()).toEqual(["us_stocks", "bonds", "cash", "crypto", "unclassified"]);
    const cash = document.querySelector<SVGPathElement>('path[data-class="cash"]')!.getAttribute("d")!;
    const corners = cash.slice(1, -1).split("L");
    // Forward along the tops, back along the bottoms: the last day's top and
    // bottom meet.
    expect(corners[2]).toBe(corners[3]);
  });

  it("keeps the stack inside the plot: the bands fill from 0% to 100%", () => {
    draw();
    const ys = (cls: string) => document.querySelector(`path[data-class="${cls}"]`)!.getAttribute("d")!
      .slice(1, -1).split("L").map((pt) => Number(pt.split(",")[1]));
    const bottom = Math.max(...ys("us_stocks"));
    const top = Math.min(...ys("cash"));
    expect(bottom).toBeGreaterThan(top);
    // On the first day US stocks (60%) is twice as tall as bonds (30%): a
    // path's points are the three tops, then the three bottoms backwards.
    const us = ys("us_stocks");
    const bonds = ys("bonds");
    expect((us[5] - us[0]) / (bonds[5] - bonds[0])).toBeCloseTo(2, 1);
  });

  it("lists the end of the period's shares as its legend, negative cash included", () => {
    draw();
    expect(screen.getByRole("list", { name: "Shares at the end of the period" }).textContent)
      .toBe("US stocks 52.2%Bonds 40.0%Cash -2.6%Crypto 3.5%Unclassified 7.0%");
  });

  it("shows a day's classes with value and share in its day card, negative cash listed", () => {
    draw();
    const chart = screen.getByRole("img");
    const card = screen.getByTestId("chart-day-card");
    expect(card).toHaveClass("hidden");
    fireEvent.keyDown(chart, { key: "End" });
    expect(screen.getByTestId("chart-header")).toHaveTextContent("$11,500.00Nov 17, 2026");
    expect(screen.getByTestId("chart-crosshair")).toBeInTheDocument();
    // The card is visual only (the header row says the day): read its rows.
    const rows = [...card.querySelectorAll("tr")].map((r) => r.textContent);
    expect(rows).toEqual([
      "US stocks$6,000.0052.2%",
      "Bonds$4,600.0040.0%",
      "Cash-$300.00-2.6%",
      "Crypto$400.003.5%",
      "Unclassified$800.007.0%",
    ]);
    fireEvent.keyDown(chart, { key: "Home" });
    expect([...card.querySelectorAll("tr")].map((r) => r.textContent)).toEqual([
      "US stocks$6,000.0060.0%", "Bonds$3,000.0030.0%", "Cash$1,000.0010.0%",
    ]);
    fireEvent.keyDown(chart, { key: "Escape" });
    expect(card).toHaveClass("hidden");
  });

  it("labels the months under the chart", () => {
    draw();
    expect(screen.getByTestId("chart-axis")).toHaveTextContent("Jan 2026");
  });

  it("says when the period has no mix to draw", () => {
    draw(allocationHistoryOut({ points: [], end_shares: {} }));
    expect(screen.getByText("No mix for this period.")).toBeInTheDocument();
    expect(screen.queryByRole("img")).toBeNull();
  });
});
