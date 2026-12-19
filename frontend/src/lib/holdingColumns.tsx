import { useState, type ReactNode } from "react";
import type { components } from "../api/schema";
import { GainText, pctText } from "../components/HoldingLinks";
import { Rate, Unknown } from "../components/PerformanceFigures";
import { fmtQuantity } from "../pages/Positions";
import { formatDate } from "./dates";
import { formatCoinPrice, formatMoney, moneySign } from "./money";
import { pointsText, toneClass } from "./performance";

type PortfolioAccount = components["schemas"]["PortfolioAccountOut"];
type LinePerformance = components["schemas"]["PortfolioPerformanceOut"];
type Benchmark = components["schemas"]["PortfolioBenchmarkOut"];
type Lot = components["schemas"]["LotPageOut"]["lots"][number];
type Amount = string | null | undefined;

/** The Holdings tab's column sets (#1343, #1344; custom sets #1347,
 * decision 372). Every column is a figure GET /holdings/portfolio (or, on a
 * lot row, GET /positions/{id}/lots) already returns: a set only chooses
 * and orders them, and the browser computes nothing. */
export type ColumnKey =
  | "shares" | "price" | "price_as_of" | "value" | "cost_basis" | "total_gain" | "gain_pct" | "weight"
  | "short_term" | "long_term" | "lots" | "added" | "period_gain" | "paid_out" | "return" | "vs_benchmark";

/** A holding row's figures: an account's line (or a part of one), or a
 * security summed across accounts, which has no single price date or lot
 * count. */
export type HoldingFigures = {
  quantity: Amount; price: Amount; market_value: Amount; unrealized_gain: Amount; gain_pct: Amount;
  weight_pct: Amount; short_term_gain?: Amount; long_term_gain?: Amount; cost_basis: Amount; kind: string;
  price_as_of?: Amount; open_lots?: number | null;
  performance?: LinePerformance | null;
};

/** What a cell is drawn with: the account's currency, the benchmark the
 * read compared with, and the set (a gain shows its percent beside it
 * unless the set has the percent as its own column). */
type Context = { currency: string; benchmark: Benchmark | null | undefined; set: ColumnSet };
type LotCell = (lot: Lot, context: Context) => ReactNode;

const DASH = <span className="text-muted-foreground">—</span>;
const money = (value: Amount, { currency }: Context) => formatMoney(value, { currency });
const percentBeside = (pct: Amount, { set }: Context) => (set.columns.includes("gain_pct") ? null : pct);
const signedPct = (pct: Amount) =>
  pct == null ? DASH : <span className={toneClass(pct)}>{pctText(pct, { sign: true })}</span>;

/** A period figure of an account, a line or a summed security (#1344). A
 * read without a period has none: a dash. An empty comparison says why:
 * the answer's benchmark first (no provider, still fetching), else the
 * row's. */
const periodCell = (pick: (p: LinePerformance, context: Context) => ReactNode) =>
  (p: LinePerformance | null | undefined, context: Context) => (p ? pick(p, context) : DASH);

const PERIOD = {
  added: periodCell((p, { currency }) => moneySign(p.added) === 0 ? DASH
    : <span className="text-muted-foreground">{formatMoney(p.added, { currency, signDisplay: "always" })}</span>),
  period_gain: periodCell((p, { currency }) => p.gain == null ? <Unknown reason={p.reason} />
    : <GainText amount={p.gain} pct={null} currency={currency} />),
  paid_out: periodCell((p, { currency }) => moneySign(p.paid_out) === 0 ? DASH
    : <span className="text-muted-foreground">{formatMoney(p.paid_out, { currency })}</span>),
  return: periodCell((p) => <Rate rate={p.return} short reason={p.reason} />),
  vs_benchmark: periodCell((p, { benchmark }) => !benchmark ? DASH
    : p.vs_benchmark_points == null ? <Unknown reason={benchmark.reason ?? p.reason} />
    : <span className={`whitespace-nowrap ${toneClass(p.vs_benchmark_points)}`}>{pointsText(p.vs_benchmark_points)}</span>),
};

type Column = {
  label: string;
  /** Needs the portfolio read with a period. */
  period?: boolean;
  /** Kept at phone width (at most three of a set's). */
  narrow?: boolean;
  holding: (row: HoldingFigures, context: Context) => ReactNode;
  /** An account heading's cell; none: a dash. */
  account?: (account: PortfolioAccount, context: Context) => ReactNode;
  /** A lot row's cell; none: a dash. */
  lot?: LotCell;
};

const lotGain: LotCell = (lot, context) => <GainText amount={lot.unrealized_gain} pct={null} currency={context.currency} />;

/** The catalog, in the order the Customize dialog lists it. "—" where the
 * read has no such figure for the row: a summed row has no price date or
 * lot count, an account no shares, price, weight or term split. */
export const CATALOG: Record<ColumnKey, Column> = {
  shares: {
    label: "Shares",
    holding: (row) => fmtQuantity(row.quantity),
    lot: (lot) => fmtQuantity(lot.remaining),
  },
  price: {
    label: "Price",
    holding: (row, context) => row.price == null ? "—"
      : row.kind === "crypto" ? formatCoinPrice(row.price, { currency: context.currency }) : money(row.price, context),
  },
  price_as_of: {
    label: "Price date",
    holding: (row) => row.price_as_of ? formatDate(row.price_as_of) : DASH,
  },
  value: {
    label: "Value",
    narrow: true,
    holding: (row, context) => money(row.market_value, context),
    account: (account, context) => money(account.total, context),
    lot: (lot, context) => money(lot.market_value, context),
  },
  cost_basis: {
    label: "Cost basis",
    holding: (row, context) => row.cost_basis == null ? DASH : money(row.cost_basis, context),
    account: (account, context) => account.cost_basis == null ? DASH : money(account.cost_basis, context),
    lot: (lot, context) => money(lot.remaining_basis, context),
  },
  total_gain: {
    label: "Total gain",
    narrow: true,
    holding: (row, context) =>
      <GainText amount={row.unrealized_gain} pct={percentBeside(row.gain_pct, context)} currency={context.currency} />,
    account: (account, context) =>
      <GainText amount={account.unrealized_gain} pct={percentBeside(account.gain_pct, context)} currency={context.currency} />,
    lot: (lot, context) =>
      <GainText amount={lot.unrealized_gain} pct={percentBeside(lot.gain_pct, context)} currency={context.currency} />,
  },
  gain_pct: {
    label: "Total gain %",
    holding: (row) => signedPct(row.gain_pct),
    account: (account) => signedPct(account.gain_pct),
    lot: (lot) => signedPct(lot.gain_pct),
  },
  weight: {
    label: "Weight",
    holding: (row) => <span className="text-muted-foreground">{pctText(row.weight_pct)}</span>,
  },
  short_term: {
    label: "Short-term",
    narrow: true,
    holding: (row, context) => <GainText amount={row.short_term_gain} pct={null} currency={context.currency} />,
    lot: (lot, context) => lot.term === "long" ? DASH : lotGain(lot, context),
  },
  long_term: {
    label: "Long-term",
    narrow: true,
    holding: (row, context) => <GainText amount={row.long_term_gain} pct={null} currency={context.currency} />,
    lot: (lot, context) => lot.term === "long" ? lotGain(lot, context) : DASH,
  },
  lots: {
    label: "Lots",
    holding: (row) => row.open_lots ? String(row.open_lots) : DASH,
  },
  added: {
    label: "You added",
    period: true,
    holding: (row, context) => PERIOD.added(row.performance, context),
    account: (account, context) => PERIOD.added(account.performance, context),
  },
  period_gain: {
    label: "Gain",
    period: true,
    holding: (row, context) => PERIOD.period_gain(row.performance, context),
    account: (account, context) => PERIOD.period_gain(account.performance, context),
  },
  paid_out: {
    label: "Paid out",
    period: true,
    holding: (row, context) => PERIOD.paid_out(row.performance, context),
    account: (account, context) => PERIOD.paid_out(account.performance, context),
  },
  return: {
    label: "Your return",
    period: true,
    narrow: true,
    holding: (row, context) => PERIOD.return(row.performance, context),
    account: (account, context) => PERIOD.return(account.performance, context),
    // Not the period's: a lot's return runs from its purchase (#1344).
    lot: (lot) => (
      <span className="whitespace-nowrap">
        <Rate rate={lot.total_return} short />
        <span className="ml-1 text-xs text-muted-foreground">since bought</span>
      </span>
    ),
  },
  vs_benchmark: {
    label: "vs benchmark",
    period: true,
    holding: (row, context) => PERIOD.vs_benchmark(row.performance, context),
    account: (account, context) => PERIOD.vs_benchmark(account.performance, context),
  },
};

export const COLUMN_KEYS = Object.keys(CATALOG) as ColumnKey[];

export type BuiltInSet = "simple" | "performance" | "tax";

/** A column set: one of the three built in, or one saved in this browser. */
export type ColumnSet = {
  id: string;
  name: string;
  columns: ColumnKey[];
  builtIn: boolean;
  /** Lot cells that replace the catalog's in this set. */
  lot?: Partial<Record<ColumnKey, LotCell>>;
  /** A lot's head says the day it turns long-term (Tax). */
  lotLongNote?: boolean;
};

/** Simple, Performance and Tax, drawn as before #1347. Simple's lot rows
 * show the cost per share in the Price column and the term in Weight. */
export const BUILT_IN_SETS: Record<BuiltInSet, ColumnSet> = {
  simple: {
    id: "simple", name: "Simple", builtIn: true,
    columns: ["shares", "price", "value", "total_gain", "weight"],
    lot: {
      price: (lot, context) => <span className="text-muted-foreground">{money(lot.current_basis_per_share, context)} cost</span>,
      weight: (lot) => <span className="text-muted-foreground">{lot.term === "long" ? "Long" : "Short"}</span>,
    },
  },
  performance: {
    id: "performance", name: "Performance", builtIn: true,
    columns: ["value", "added", "period_gain", "return", "vs_benchmark"],
  },
  tax: {
    id: "tax", name: "Tax", builtIn: true, lotLongNote: true,
    columns: ["shares", "cost_basis", "value", "short_term", "long_term"],
  },
};

export const isBuiltIn = (choice: string): choice is BuiltInSet => Object.hasOwn(BUILT_IN_SETS, choice);

/** The set as an agent pick names it (decision 372): a built-in's own
 * name, else "custom". */
export const anchorColumns = (choice: string): BuiltInSet | "custom" => (isBuiltIn(choice) ? choice : "custom");

export const needsPeriod = (set: ColumnSet) => set.columns.some((key) => CATALOG[key].period);
export const needsReturns = (set: ColumnSet) => set.columns.includes("return");

/** A column's heading; the comparison names the benchmark the read used. */
export const headOf = (key: ColumnKey, benchmark: string | null | undefined) =>
  key === "vs_benchmark" && benchmark ? `vs ${benchmark}` : CATALOG[key].label;

/** Which of a set's columns step aside at phone width: all but Value and
 * the set's first two other narrow-safe columns. For the built-ins these
 * are the masks drawn before (Simple keeps Value and the gain, Performance
 * Value and the return, Tax Value and both terms). */
export function phoneHidden(set: ColumnSet): boolean[] {
  let kept = 0;
  return set.columns.map((key) => {
    if (key === "value") return false;
    if (CATALOG[key].narrow && kept < 2) {
      kept += 1;
      return false;
    }
    return true;
  });
}

/** The cells of the row kinds that are not a holding. */
export const holdingCells = (set: ColumnSet, row: HoldingFigures, currency: string, benchmark?: Benchmark | null) =>
  set.columns.map((key) => CATALOG[key].holding(row, { currency, benchmark, set }));

export const accountCells = (set: ColumnSet, account: PortfolioAccount, benchmark?: Benchmark | null) =>
  set.columns.map((key) => CATALOG[key].account?.(account, { currency: account.currency, benchmark, set }) ?? DASH);

export const lotCells = (set: ColumnSet, lot: Lot, currency: string) =>
  set.columns.map((key) => {
    const cell = set.lot?.[key] ?? CATALOG[key].lot;
    return cell ? cell(lot, { currency, benchmark: null, set }) : DASH;
  });

/** A holding's shares outside every lot: their count and value, a basis
 * that is unknown, and never a gain. */
export const notInLotCells = (set: ColumnSet, quantity: Amount, value: Amount, currency: string) =>
  set.columns.map((key) => {
    if (key === "shares") return fmtQuantity(quantity);
    if (key === "value") return formatMoney(value, { currency });
    if (key === "cost_basis") return <span className="text-muted-foreground">unknown</span>;
    if (key === "total_gain") return <span className="text-muted-foreground">basis unknown</span>;
    return DASH;
  });

/** An account's cash, or the Cash class's "Cash in your accounts": the
 * cash under Value, its weight under Weight when it has one, else blank. */
export const cashCells = (set: ColumnSet, cash: Amount, currency: string, weight?: Amount) =>
  set.columns.map((key) => {
    if (key === "value") return formatMoney(cash, { currency });
    if (key === "weight" && weight !== undefined) return pctText(weight);
    return "";
  });

/** A set the person saved in this browser. */
export type SavedSet = { id: string; name: string; columns: ColumnKey[] };

export const COLUMN_SETS_KEY = "purser.investments.columnSets";
export const MAX_SAVED_SETS = 12;
export const MIN_COLUMNS = 2;
export const MAX_COLUMNS = 8;
export const MAX_NAME = 40;

/** A stored set, as this catalog reads it: a column it no longer has is
 * dropped; a set the dialog could not have saved (no name or one over 40
 * characters, a built-in's id, more than eight columns, or left without
 * Value or with fewer than two) is none. */
function cleaned(stored: unknown): SavedSet | null {
  if (!stored || typeof stored !== "object") return null;
  const { id, name, columns } = stored as Record<string, unknown>;
  if (typeof id !== "string" || isBuiltIn(id) || typeof name !== "string" || !Array.isArray(columns)) return null;
  if (name.trim() === "" || name.length > MAX_NAME) return null;
  const known = [...new Set(columns.filter((key): key is ColumnKey => typeof key === "string" && Object.hasOwn(CATALOG, key)))];
  if (!known.includes("value") || known.length < MIN_COLUMNS || known.length > MAX_COLUMNS) return null;
  return { id, name, columns: known };
}

/** The sets this browser keeps: the first twelve it can read, one per id. */
export function readSavedSets(): SavedSet[] {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(COLUMN_SETS_KEY) ?? "[]");
    if (!Array.isArray(parsed)) return [];
    const sets: SavedSet[] = [];
    for (const stored of parsed) {
      const set = cleaned(stored);
      if (set && !sets.some((s) => s.id === set.id)) sets.push(set);
    }
    return sets.slice(0, MAX_SAVED_SETS);
  } catch {
    return [];
  }
}

/** The set a choice names: a built-in, a saved set's id, else Simple (a
 * deleted set). */
export function columnSetOf(choice: string, saved: readonly SavedSet[]): ColumnSet {
  if (isBuiltIn(choice)) return BUILT_IN_SETS[choice];
  const set = saved.find((s) => s.id === choice);
  return set ? { ...set, builtIn: false } : BUILT_IN_SETS.simple;
}

/** A new set's id. Not `crypto.randomUUID`, which a page served over LAN
 * HTTP does not have. */
export function newSetId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  return `set-${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
}

/** The sets saved in this browser, with saving and deleting. A blocked
 * store keeps them for the visit. */
export function useColumnSets() {
  const [saved, setSaved] = useState<SavedSet[]>(readSavedSets);
  const store = (change: (current: SavedSet[]) => SavedSet[]) =>
    setSaved((current) => {
      const next = change(current);
      try {
        window.localStorage.setItem(COLUMN_SETS_KEY, JSON.stringify(next));
      } catch {
        // Storage unavailable: the sets last for this visit.
      }
      return next;
    });
  const save = (set: SavedSet) =>
    store((current) => current.some((s) => s.id === set.id)
      ? current.map((s) => (s.id === set.id ? set : s))
      : [...current, set]);
  const remove = (id: string) => store((current) => current.filter((s) => s.id !== id));
  return { saved, save, remove };
}
