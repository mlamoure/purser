import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { GainText, pctText } from "../components/HoldingLinks";
import { Rate, Unknown } from "../components/PerformanceFigures";
import { TooltipProvider } from "../components/Tooltip";
import { fmtQuantity } from "../pages/Positions";
import { portfolioAccountOut } from "../test/fixtures";
import {
  BUILT_IN_SETS,
  CATALOG,
  COLUMN_KEYS,
  COLUMN_SETS_KEY,
  accountCells,
  anchorColumns,
  cashCells,
  columnSetOf,
  headOf,
  holdingCells,
  lotCells,
  needsPeriod,
  needsReturns,
  notInLotCells,
  phoneHidden,
  readSavedSets,
  type BuiltInSet,
  type ColumnSet,
  type HoldingFigures,
} from "./holdingColumns";
import { formatCoinPrice, formatMoney, moneySign } from "./money";
import { pointsText, toneClass } from "./performance";

type Lot = components["schemas"]["LotPageOut"]["lots"][number];
type Benchmark = components["schemas"]["PortfolioBenchmarkOut"];
type Perf = components["schemas"]["PortfolioPerformanceOut"];

/* The Holdings table's cells as drawn before #1347, kept here verbatim as
 * the measure the built-in sets are held to. */
const DASH = <span className="text-muted-foreground">—</span>;
const before = {
  heads: (columns: BuiltInSet, benchmark: string | null | undefined): string[] => ({
    simple: ["Shares", "Price", "Value", "Total gain", "Weight"],
    performance: ["Value", "You added", "Gain", "Your return", benchmark ? `vs ${benchmark}` : "vs benchmark"],
    tax: ["Shares", "Cost basis", "Value", "Short-term", "Long-term"],
  })[columns],
  wide: { simple: [true, true, false, false, true], performance: [false, true, true, false, true], tax: [true, true, false, false, false] },
  performanceCells(item: Pick<HoldingFigures, "market_value" | "performance">, currency: string, benchmark: Benchmark | null | undefined): ReactNode[] {
    const p = item.performance;
    const money = (value: string | null | undefined) => formatMoney(value, { currency });
    return [
      money(item.market_value),
      !p || moneySign(p.added) === 0 ? DASH
        : <span key="a" className="text-muted-foreground">{formatMoney(p.added, { currency, signDisplay: "always" })}</span>,
      !p ? DASH : p.gain == null ? <Unknown key="g" reason={p.reason} />
        : <GainText key="g" amount={p.gain} pct={null} currency={currency} />,
      !p ? DASH : <Rate key="r" rate={p.return} short reason={p.reason} />,
      !p || !benchmark ? DASH : p.vs_benchmark_points == null ? <Unknown key="v" reason={benchmark.reason ?? p.reason} />
        : <span key="v" className={`whitespace-nowrap ${toneClass(p.vs_benchmark_points)}`}>{pointsText(p.vs_benchmark_points)}</span>,
    ];
  },
  cells(item: HoldingFigures, currency: string, columns: BuiltInSet, benchmark?: Benchmark | null): ReactNode[] {
    const money = (value: string | null | undefined) => formatMoney(value, { currency });
    if (columns === "performance") return before.performanceCells(item, currency, benchmark);
    if (columns === "tax") {
      return [
        fmtQuantity(item.quantity),
        item.cost_basis == null ? <span className="text-muted-foreground">—</span> : money(item.cost_basis),
        money(item.market_value),
        <GainText key="s" amount={item.short_term_gain} pct={null} currency={currency} />,
        <GainText key="l" amount={item.long_term_gain} pct={null} currency={currency} />,
      ];
    }
    return [
      fmtQuantity(item.quantity),
      item.price == null ? "—" : item.kind === "crypto" ? formatCoinPrice(item.price, { currency }) : money(item.price),
      money(item.market_value),
      <GainText key="g" amount={item.unrealized_gain} pct={item.gain_pct} currency={currency} />,
      <span key="w" className="text-muted-foreground">{pctText(item.weight_pct)}</span>,
    ];
  },
  lot(lot: Lot, currency: string, columns: BuiltInSet): ReactNode[] {
    const money = (value: string | null | undefined) => formatMoney(value, { currency });
    const dash = <span className="text-muted-foreground">—</span>;
    const long = lot.term === "long";
    const gain = <GainText amount={lot.unrealized_gain} pct={null} currency={currency} />;
    return columns === "tax"
      ? [fmtQuantity(lot.remaining), money(lot.remaining_basis), money(lot.market_value), long ? dash : gain, long ? gain : dash]
      : columns === "performance"
        ? [money(lot.market_value), dash, dash, (
          <span key="r" className="whitespace-nowrap">
            <Rate rate={lot.total_return} short />
            <span className="ml-1 text-xs text-muted-foreground">since bought</span>
          </span>
        ), dash]
      : [
        fmtQuantity(lot.remaining),
        <span key="c" className="text-muted-foreground">{money(lot.current_basis_per_share)} cost</span>,
        money(lot.market_value),
        <GainText key="g" amount={lot.unrealized_gain} pct={lot.gain_pct} currency={currency} />,
        <span key="t" className="text-muted-foreground">{long ? "Long" : "Short"}</span>,
      ];
  },
  notInLot(columns: BuiltInSet, quantity: string, value: string, currency: string): ReactNode[] {
    const money = (v: string) => formatMoney(v, { currency });
    const dash = <span className="text-muted-foreground">—</span>;
    return columns === "tax"
      ? [fmtQuantity(quantity), <span key="u" className="text-muted-foreground">unknown</span>, money(value), dash, dash]
      : columns === "performance" ? [money(value), dash, dash, dash, dash]
      : [fmtQuantity(quantity), dash, money(value), <span key="b" className="text-muted-foreground">basis unknown</span>, dash];
  },
  cash(columns: BuiltInSet, cash: string, weight: string | null): ReactNode[] {
    const money = formatMoney(cash, { currency: "USD" });
    return columns === "tax" ? ["", "", money, "", ""]
      : columns === "performance" ? [money, "", "", "", ""]
      : ["", "", money, "", pctText(weight)];
  },
  classCash(columns: BuiltInSet, cash: string): ReactNode[] {
    const money = formatMoney(cash, { currency: "USD" });
    return columns === "performance" ? [money, "", "", "", ""] : ["", "", money, "", ""];
  },
};

const html = (cells: ReactNode[]) => cells.map((cell) => renderToStaticMarkup(<TooltipProvider>{cell}</TooltipProvider>));
const BUILT_INS = ["simple", "performance", "tax"] as const;

const perf = (over: Partial<Perf> = {}): Perf => ({
  added: "250.0000", basis: "1000.0000", gain: "120.0000", paid_out: "10.0000", reason: null,
  return: { value: "12.40", basis: "whole_period" }, vs_benchmark_points: "1.25", ...over,
} as Perf);
const line = (over: Partial<HoldingFigures> = {}): HoldingFigures => ({
  quantity: "10.500000", price: "150.000000", price_as_of: "2026-11-20", market_value: "1575.0000",
  cost_basis: "1000.0000", unrealized_gain: "575.0000", gain_pct: "57.50", weight_pct: "62.50",
  short_term_gain: "75.0000", long_term_gain: "500.0000", kind: "security", open_lots: 2, performance: perf(), ...over,
});
const LINES: HoldingFigures[] = [
  line(),
  line({ kind: "crypto", price: "0.000123450", unrealized_gain: "-20.0000", gain_pct: "-3.10" }),
  line({ price: null, market_value: null, cost_basis: null, unrealized_gain: null, gain_pct: null, short_term_gain: null, long_term_gain: null }),
  line({ performance: null }),
  line({ performance: perf({ added: "0", gain: null, reason: "no_basis", return: { value: null, reason: "no_basis" }, vs_benchmark_points: null } as Partial<Perf>) }),
  // A security summed across accounts: no price date or lot count.
  { ...line(), price_as_of: undefined, open_lots: undefined },
];
const BENCHMARKS: (Benchmark | null)[] = [null, { symbol: "VTI", as_of: "2026-11-20", reason: null }, { symbol: "VTI", as_of: null, reason: "pending" }];
const lot = (over: Partial<Lot> = {}): Lot => ({
  id: "lot-1", acquired_on: "2025-03-01", remaining: "40", market_value: "2400.0000", current_basis_per_share: "40.00",
  remaining_basis: "1600.0000", unrealized_gain: "800.0000", gain_pct: "50.00", term: "long", long_on: null,
  total_return: { value: "18.20", basis: "yearly" }, ...over,
} as Lot);
const LOTS = [lot(), lot({ term: "short", unrealized_gain: "-15.0000", gain_pct: "-1.20", long_on: "2027-03-02" }),
  lot({ remaining_basis: null, current_basis_per_share: null, unrealized_gain: null, gain_pct: null, total_return: null } as Partial<Lot>)];

beforeEach(() => window.localStorage.clear());

describe("The built-in column sets draw as before #1347 (decision 372)", () => {
  it.each(BUILT_INS)("%s: the heads and the phone-width columns", (name) => {
    const set = BUILT_IN_SETS[name];
    for (const benchmark of [null, "VTI"]) {
      expect(set.columns.map((key) => headOf(key, benchmark))).toEqual(before.heads(name, benchmark));
    }
    expect(phoneHidden(set)).toEqual(before.wide[name]);
  });

  it.each(BUILT_INS)("%s: line and summed rows", (name) => {
    for (const row of LINES) {
      for (const benchmark of BENCHMARKS) {
        expect(html(holdingCells(BUILT_IN_SETS[name], row, "USD", benchmark))).toEqual(html(before.cells(row, "USD", name, benchmark)));
      }
    }
  });

  it("performance: the account's own figures for the period", () => {
    const account = portfolioAccountOut({ total: "2400.0000", performance: perf() });
    for (const benchmark of BENCHMARKS) {
      expect(html(accountCells(BUILT_IN_SETS.performance, account, benchmark)))
        .toEqual(html(before.performanceCells({ market_value: account.total, performance: account.performance }, "USD", benchmark)));
    }
  });

  it.each(BUILT_INS)("%s: lot rows, Simple's cost per share and term included", (name) => {
    for (const each of LOTS) {
      expect(html(lotCells(BUILT_IN_SETS[name], each, "USD"))).toEqual(html(before.lot(each, "USD", name)));
    }
  });

  it.each(BUILT_INS)("%s: Not in a lot and the Cash rows", (name) => {
    const set = BUILT_IN_SETS[name];
    expect(html(notInLotCells(set, "2.5", "150.0000", "USD"))).toEqual(html(before.notInLot(name, "2.5", "150.0000", "USD")));
    expect(html(cashCells(set, "500.0000", "USD", "20.83"))).toEqual(html(before.cash(name, "500.0000", "20.83")));
    expect(html(cashCells(set, "100.0000", "USD"))).toEqual(html(before.classCash(name, "100.0000")));
  });
});

describe("The column catalog (#1347)", () => {
  const custom = (columns: ColumnSet["columns"]): ColumnSet => ({ id: "set-1", name: "Mine", columns, builtIn: false });
  const every = custom(COLUMN_KEYS);
  const text = (cells: ReactNode[]) => html(cells).map((cell) => cell.replace(/<[^>]+>/g, ""));

  it("draws every column for every row kind", () => {
    const benchmark = BENCHMARKS[1];
    const keys = COLUMN_KEYS;
    expect(text(holdingCells(every, line(), "USD", benchmark))).toEqual([
      "10.5", "$150.00", "Nov 20, 2026", "$1,575.00", "$1,000.00", "+$575.00", "+57.5%", "62.5%",
      "+$75.00", "+$500.00", "2", "+$250.00", "+$120.00", "$10.00", "12.4%", "+1.25 pts",
    ]);
    // A summed security has no price date or lot count.
    const summed = text(holdingCells(every, { ...line(), price_as_of: undefined, open_lots: undefined }, "USD", benchmark));
    expect(summed[keys.indexOf("price_as_of")]).toBe("—");
    expect(summed[keys.indexOf("lots")]).toBe("—");
    const account = portfolioAccountOut({ total: "2400.0000", cost_basis: "2000.0000", unrealized_gain: "400.0000", gain_pct: "20.00", performance: perf() });
    expect(text(accountCells(every, account, benchmark))).toEqual([
      "—", "—", "—", "$2,400.00", "$2,000.00", "+$400.00", "+20%", "—",
      "—", "—", "—", "+$250.00", "+$120.00", "$10.00", "12.4%", "+1.25 pts",
    ]);
    expect(text(lotCells(every, LOTS[1], "USD"))).toEqual([
      "40", "—", "—", "$2,400.00", "$1,600.00", "-$15.00", "-1.2%", "—",
      "-$15.00", "—", "—", "—", "—", "—", "18.2%/yrsince bought", "—",
    ]);
    expect(text(notInLotCells(every, "2.5", "150.0000", "USD"))).toEqual([
      "2.5", "—", "—", "$150.00", "unknown", "basis unknown", "—", "—", "—", "—", "—", "—", "—", "—", "—", "—",
    ]);
    expect(text(cashCells(every, "500.0000", "USD", "20.83"))).toEqual([
      "", "", "", "$500.00", "", "", "", "20.83%", "", "", "", "", "", "", "", "",
    ]);
    expect(keys.map((key) => CATALOG[key].label)).toContain("Price date");
  });

  it("puts a gain's percent beside it only when the set has no percent column", () => {
    expect(text(holdingCells(custom(["value", "total_gain"]), line(), "USD"))[1]).toBe("+$575.00+57.5%");
    expect(text(holdingCells(custom(["value", "total_gain", "gain_pct"]), line(), "USD")).slice(1)).toEqual(["+$575.00", "+57.5%"]);
  });

  it("keeps Value and at most two more narrow-safe columns at phone width, in the set's order", () => {
    expect(phoneHidden(custom(["shares", "long_term", "value", "return", "total_gain", "weight"])))
      .toEqual([true, false, false, false, true, true]);
    // Value stays even after three other narrow-safe columns.
    expect(phoneHidden(custom(["short_term", "long_term", "return", "value"]))).toEqual([false, false, true, false]);
  });

  it("asks the period read for a period column and the lots' returns for Your return", () => {
    expect(needsPeriod(custom(["value", "paid_out"]))).toBe(true);
    expect(needsPeriod(custom(["value", "lots", "price_as_of"]))).toBe(false);
    expect(needsReturns(custom(["value", "return"]))).toBe(true);
    expect(needsReturns(BUILT_IN_SETS.tax)).toBe(false);
  });

  it("names a saved set custom to the agent", () => {
    expect(anchorColumns("tax")).toBe("tax");
    expect(anchorColumns("set-1")).toBe("custom");
  });
});

describe("Saved sets (#1347)", () => {
  it("reads the sets this browser keeps, dropping a column the catalog no longer has", () => {
    window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify([
      { id: "set-1", name: "Income", columns: ["value", "retired_column", "paid_out"] },
      { id: "set-2", name: "No value", columns: ["shares", "price"] },
      { id: "set-3", name: "Too few", columns: ["value", "gone"] },
      { name: "No id", columns: ["value", "shares"] },
    ]));
    expect(readSavedSets()).toEqual([{ id: "set-1", name: "Income", columns: ["value", "paid_out"] }]);
  });

  it("falls back to Simple for a set no longer kept", () => {
    const saved = [{ id: "set-1", name: "Income", columns: ["value", "paid_out"] as ColumnSet["columns"] }];
    expect(columnSetOf("set-1", saved)).toMatchObject({ name: "Income", builtIn: false });
    expect(columnSetOf("set-9", saved)).toBe(BUILT_IN_SETS.simple);
    expect(columnSetOf("tax", saved)).toBe(BUILT_IN_SETS.tax);
  });

  it("reads no set a browser could not have saved", () => {
    const ok = (i: number) => ({ id: `set-${i}`, name: `Set ${i}`, columns: ["value", "shares"] });
    window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify([
      ok(1),
      { id: "set-2", name: "Nine", columns: ["value", "shares", "price", "price_as_of", "cost_basis", "total_gain", "gain_pct", "weight", "lots"] },
      { id: "set-3", name: "x".repeat(41), columns: ["value", "shares"] },
      { id: "set-4", name: "   ", columns: ["value", "shares"] },
      { ...ok(1), name: "Same id" },
      { id: "tax", name: "Not Tax", columns: ["value", "shares"] },
      ...Array.from({ length: 12 }, (_, i) => ok(i + 10)),
    ]));
    // The first twelve good sets, the duplicate id and a built-in's id left out.
    expect(readSavedSets().map((set) => set.id)).toEqual([1, ...Array.from({ length: 11 }, (_, i) => i + 10)].map((i) => `set-${i}`));
  });

  it("reads nothing from a store that is not a list", () => {
    window.localStorage.setItem(COLUMN_SETS_KEY, "{not json");
    expect(readSavedSets()).toEqual([]);
  });
});
