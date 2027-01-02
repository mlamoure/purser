import { Fragment, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronRight } from "lucide-react";
import { Link } from "react-router-dom";
import { Pickable, usePickable } from "../agent-ui/Pickable";
import { AgentLiveTag } from "../agent-ui/LiveRow";
import { TransactionPin, useHoldingPins } from "../agent-ui/TransactionPins";
import { useLiveHighlight } from "../agent-ui/useLiveHighlight";
import { holdingAnchor, holdingPinKey, lotAnchor, type HoldingsShown } from "../agent-ui/holdingAnchors";
import type { Anchor } from "../agent-ui/types";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatDate } from "../lib/dates";
import { providerName } from "../lib/feedProviders";
import {
  assetClassColor,
  assetClassLabel,
  investmentGroupLabel,
  investmentKindLabel,
  taxTreatmentLabel,
  type InvestmentGroup,
} from "../lib/labels";
import { formatMoney, moneySign } from "../lib/money";
import { cn } from "../lib/utils";
import { lotSource } from "../pages/holding/LotDrawer";
import {
  BUILT_IN_SETS,
  accountCells,
  anchorColumns,
  cashCells,
  columnSetOf,
  headOf,
  holdingCells,
  isBuiltIn,
  lotCells,
  needsPeriod,
  needsReturns,
  notInLotCells,
  phoneHidden,
  readSavedSets,
  useColumnSets,
  MAX_SAVED_SETS,
  type BuiltInSet,
  type ColumnSet,
} from "../lib/holdingColumns";
import { PERIOD_OPTIONS, isPeriod, type Period, type PerformanceView } from "../lib/performance";
import { useLedgerToday } from "../lib/clock";
import { DateInput } from "./DateInput";
import { GainText, UnvestedBlock, holdingLinkStyle, holdingPath, pctText } from "./HoldingLinks";
import { useCollapsedGroups } from "./AccountsTable";
import { ColumnSetDialog } from "./ColumnSetDialog";
import { LotImportDialog } from "./LotImportDialog";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "./Menu";
import { Segmented } from "./Segmented";
import { StatTile } from "./StatTile";
import { Hint } from "./Tooltip";
import { Badge, Button, Input, Label, Table, Td, Th } from "./ui";

export type Portfolio = components["schemas"]["PortfolioOut"];
type PortfolioAccount = components["schemas"]["PortfolioAccountOut"];
type Line = components["schemas"]["PortfolioLineOut"];
type Section = components["schemas"]["PortfolioSectionOut"];
type LotPage = components["schemas"]["LotPageOut"];
type Holding = Section["holdings"][number];

export type GroupBy = "account" | "holding" | "tax_treatment" | "asset_class";

export const GROUP_BY_OPTIONS: { value: GroupBy; label: string }[] = [
  { value: "account", label: "Account" },
  { value: "holding", label: "Holding" },
  { value: "tax_treatment", label: "Tax type" },
  { value: "asset_class", label: "Asset class" },
];

/** What a tax type means, under its heading. */
const TAX_NOTES: Record<string, string> = {
  taxable: "gains are taxed when you sell",
  tax_deferred: "taxed when you withdraw",
  tax_free: "no tax on growth",
};

/** The Investments page's and an account page's holdings (#1343): GET
 * /holdings/portfolio for a scope (an account group, or one account) and a
 * grouping. Every figure, subtotal, weight and gain by term comes from the
 * server; the page only formats and filters by the text typed. */
export const portfolioQuery = (query: {
  group?: InvestmentGroup;
  account?: string;
  group_by?: GroupBy;
  period?: Period;
  benchmark?: string;
  as_of?: string;
}) => ({
  queryKey: ["holdings-portfolio", query],
  placeholderData: keepPreviousData,
  queryFn: async (): Promise<Portfolio> => {
    const { data, error } = await api.GET("/holdings/portfolio", { params: { query } });
    if (error || !data) throw new Error(errorDetail(error));
    return data;
  },
});

/** Where this browser remembers the Holdings choices (scope, grouping,
 * columns), like the sidebar's collapsed groups. */
export const HOLDINGS_VIEW_KEY = "purser.investments.view";
export const COLLAPSED_ACCOUNTS_KEY = "purser.investments.collapsedAccounts";

/** The Investments choices: the scope, the Holdings grouping and column
 * set (a built-in's name or a saved set's id, #1347), the period, and the
 * Allocation tab's location columns (#1345). */
export type HoldingsView = {
  scope: InvestmentGroup | "all";
  groupBy: GroupBy;
  columns: string;
  period: Period;
  location: "tax_treatment" | "group";
};

const DEFAULT_VIEW: HoldingsView = { scope: "all", groupBy: "account", columns: "simple", period: "1y", location: "tax_treatment" };

function readView(raw: string | null): HoldingsView {
  try {
    const parsed: unknown = JSON.parse(raw ?? "{}");
    const stored = (parsed && typeof parsed === "object" ? parsed : {}) as Partial<HoldingsView>;
    return {
      scope: ["all", "brokerage", "retirement", "other"].includes(stored.scope as string)
        ? (stored.scope as HoldingsView["scope"]) : DEFAULT_VIEW.scope,
      groupBy: GROUP_BY_OPTIONS.some((o) => o.value === stored.groupBy) ? stored.groupBy! : DEFAULT_VIEW.groupBy,
      columns: typeof stored.columns === "string"
        && (isBuiltIn(stored.columns) || readSavedSets().some((set) => set.id === stored.columns))
        ? stored.columns : DEFAULT_VIEW.columns,
      period: isPeriod(stored.period) ? stored.period : DEFAULT_VIEW.period,
      location: stored.location === "group" ? "group" : DEFAULT_VIEW.location,
    };
  } catch {
    return DEFAULT_VIEW;
  }
}

function storedView(): string | null {
  try {
    return window.localStorage.getItem(HOLDINGS_VIEW_KEY);
  } catch {
    return null;
  }
}

/** The one copy of the view every `useHoldingsView` reads (#1412), with the
 * stored text it was read from or written as: the page, its Holdings tab and
 * a holding's Performance card each hold the hook, and a change one makes
 * reaches the others instead of a stale copy of theirs being written back.
 * Stored text that differs from it (written elsewhere) is read again. */
let sharedView: { raw: string | null; view: HoldingsView } | undefined;
const viewListeners = new Set<() => void>();

function currentView(): HoldingsView {
  const raw = storedView();
  if (sharedView?.raw !== raw) sharedView = { raw, view: readView(raw) };
  return sharedView.view;
}

function subscribeView(listener: () => void) {
  viewListeners.add(listener);
  return () => {
    viewListeners.delete(listener);
  };
}

function changeView(change: Partial<HoldingsView>) {
  const next = { ...currentView(), ...change };
  try {
    window.localStorage.setItem(HOLDINGS_VIEW_KEY, JSON.stringify(next));
  } catch {
    // Storage unavailable: the choice lasts for this visit.
  }
  sharedView = { raw: storedView(), view: next };
  viewListeners.forEach((listener) => listener());
}

/** The Holdings choices, remembered in this browser; a blocked store keeps
 * them in memory. Every holder shares one view, and a change sets only the
 * fields it names. */
export function useHoldingsView() {
  const view = useSyncExternalStore(subscribeView, currentView);
  return [view, changeView] as const;
}

/** The Columns choice (#1347): the built-in sets as pills, then a menu
 * of the sets saved in this browser, named for the one on screen, with
 * "Customize…" (the saved set on screen: rename, reorder, delete) and "New
 * set…" (starting from the columns on screen). Twelve sets with long names
 * stay in the menu, so the control never outgrows a phone. */
export function ColumnsControl({ choice, onChoose, sets }: {
  choice: ColumnSet;
  onChoose: (choice: string) => void;
  sets: ReturnType<typeof useColumnSets>;
}) {
  const menu = useRef<HTMLButtonElement>(null);
  const [editing, setEditing] = useState<"new" | "saved" | null>(null);
  // Set as a menu item opens the dialog, so the closing menu leaves focus
  // in the dialog instead of taking it back to its trigger.
  const opening = useRef(false);
  const edit = (what: "new" | "saved") => {
    opening.current = true;
    setEditing(what);
  };
  const saved = sets.saved.find((set) => set.id === choice.id);
  const builtIns = Object.values(BUILT_IN_SETS).map((set) => ({ value: set.id, label: set.name }));
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted-foreground">
      Columns
      <Segmented label="Columns" options={builtIns} value={choice.id} onChange={onChoose} />
      <Menu>
        <MenuTrigger asChild>
          <Button ref={menu} type="button" size="sm" variant="outline"
            className={cn("h-8 max-w-48 rounded-full px-3", saved && "border-foreground/40 text-foreground")}>
            <span className="truncate">{saved ? saved.name : "Your sets"}</span>
            <ChevronDown aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
          </Button>
        </MenuTrigger>
        <MenuContent className="max-w-72" onCloseAutoFocus={(event) => {
          if (opening.current) event.preventDefault();
          opening.current = false;
        }}>
          {sets.saved.map((set) => (
            <MenuItem key={set.id} role="menuitemradio" aria-checked={set.id === choice.id}
              className={cn(set.id === choice.id && "font-semibold")} onSelect={() => onChoose(set.id)}>
              <span className="truncate">{set.name}</span>
            </MenuItem>
          ))}
          {sets.saved.length > 0 && <MenuSeparator />}
          {saved && <MenuItem onSelect={() => edit("saved")}>Customize…</MenuItem>}
          <MenuItem onSelect={() => edit("new")}>New set…</MenuItem>
        </MenuContent>
      </Menu>
      {editing && (
        <ColumnSetDialog set={editing === "saved" ? saved : undefined} start={choice.columns}
          full={sets.saved.length >= MAX_SAVED_SETS} trigger={menu.current}
          onClose={() => setEditing(null)}
          onSave={(set) => {
            sets.save(set);
            onChoose(set.id);
            setEditing(null);
          }}
          onDelete={(id) => {
            sets.remove(id);
            onChoose("simple");
            setEditing(null);
          }} />
      )}
    </span>
  );
}

/** A line's badges. Where a price comes from is not shown (#689); only a
 * price entered by hand is. */
function Flags({ line }: {
  line: {
    kind: string; manual_price: boolean; stale_price: boolean; no_price: boolean;
    unpriceable?: boolean; value_out_of_range?: boolean;
  };
}) {
  return (
    <>
      {line.kind === "crypto" && <Badge className="ml-2">crypto</Badge>}
      {line.manual_price && (
        <Hint focusable text="This price was entered by hand">
          <Badge className="ml-2">manual price</Badge>
        </Hint>
      )}
      {line.stale_price && <Badge variant="amber" className="ml-2">stale</Badge>}
      {line.no_price && <Badge variant="amber" className="ml-2">no price</Badge>}
      {line.unpriceable && (
        <Hint focusable text="The feed sent a description, not a ticker">
          <Badge variant="amber" className="ml-2">not a ticker</Badge>
        </Hint>
      )}
      {line.value_out_of_range && <Badge variant="amber" className="ml-2">check the share count</Badge>}
    </>
  );
}

type Amount = string | null | undefined;

/** Where a scaled row's mix came from, in the Allocation tab's words. */
function mixFrom(holding: Holding): string | null {
  if (holding.mix_from === "set") return holding.mix_origin === "agent" ? "set by your agent" : "set by you";
  if (holding.mix_from === "crypto") return "crypto";
  if (holding.mix_from === "cash") return "account cash";
  return null;
}

const NUMERIC = "text-right tabular-nums";

function CellRow({ head, values, columns, className, rowProps }: {
  head: ReactNode;
  values: ReactNode[];
  columns: ColumnSet;
  className?: string;
  rowProps?: Record<string, unknown>;
}) {
  const hidden = phoneHidden(columns);
  return (
    <tr {...rowProps} className={cn("hover:bg-muted/50", className)}>
      <Td>{head}</Td>
      {values.map((value, i) => (
        <Td key={i} className={cn(NUMERIC, hidden[i] && "hidden sm:table-cell")}>{value}</Td>
      ))}
    </tr>
  );
}

/** A holding or lot row to ask about (#1341 2c): pickable, and lit when a
 * live change names it (`live.type`, `live.id`: a position or a lot) or
 * changes its figures. */
function PickRow({ anchor, label, live, ...row }: Parameters<typeof CellRow>[0] & {
  anchor: Anchor;
  label: string;
  live: { type: string; id: string; values: Record<string, string | null | undefined> };
}) {
  const { props, element } = usePickable<HTMLTableRowElement>(anchor, label);
  const highlight = useLiveHighlight(live.type, live.id, live.values, element);
  return <CellRow {...row} rowProps={{ ...props, ...highlight?.props }}
    head={highlight?.agent ? <>{row.head}<AgentLiveTag /></> : row.head} />;
}

/** The figures a holding row shows, compared before and after a change. */
const shownFigures = (item: { quantity?: Amount; market_value?: Amount; cost_basis?: Amount; unrealized_gain?: Amount }) => ({
  quantity: item.quantity, market_value: item.market_value, cost_basis: item.cost_basis, unrealized_gain: item.unrealized_gain,
});

function Caret({ open, label, onClick }: { open: boolean; label: string; onClick: () => void }) {
  return (
    <button type="button" aria-expanded={open} aria-label={label} onClick={onClick}
      className="mr-1 inline-flex size-6 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
      <ChevronRight aria-hidden="true" className={cn("size-3.5 transition-transform", open && "rotate-90")} />
    </button>
  );
}

/** A holding's open lots in the same columns, then its shares outside any
 * lot, whose gain is never guessed (GET /positions/{id}/lots). */
function LotRows({ positionId, accountId, symbol, currency, columns }: {
  positionId: string;
  accountId: string;
  symbol: string;
  currency: string;
  columns: ColumnSet;
}) {
  // Under a return column each lot shows its return since it was bought
  // (#1344): its total return, with no benchmark to read.
  const returns = needsReturns(columns);
  const lots = useQuery({
    queryKey: ["position-lots", positionId, "holdings", 200, returns],
    queryFn: async (): Promise<LotPage> => {
      const { data, error } = await api.GET("/positions/{position_id}/lots", {
        params: {
          path: { position_id: positionId },
          query: { limit: 200, ...(returns ? { returns: true, benchmark: "none" } : {}) },
        },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const indent = "pl-10";
  const span = columns.columns.length + 1;
  if (!lots.data) {
    return (
      <tr><Td colSpan={span} className={cn(indent, "text-xs text-muted-foreground")}>
        {lots.error ? `Could not load the lots: ${lots.error.message}` : "Loading lots…"}
      </Td></tr>
    );
  }
  const { lots: rows, summary, unallocated_value: unallocatedValue, next_cursor: more } = lots.data;
  return (
    <>
      {rows.map((lot) => {
        const values = lotCells(columns, lot, currency);
        return (
          <PickRow columns={columns} key={lot.id} className="text-[13px]" values={values}
            anchor={lotAnchor(accountId, symbol, lot.id)} label={`Lot · ${symbol} · ${formatDate(lot.acquired_on)}`}
            live={{ type: "lot", id: lot.id, values: { remaining: lot.remaining, market_value: lot.market_value, basis: lot.remaining_basis } }}
            head={
            <div className={indent}>
              {formatDate(lot.acquired_on)}{" "}
              <span className="text-xs text-muted-foreground">
                {[lot.plan ?? (lot.acquisition !== "unknown" ? lotSource(lot.acquisition) : null),
                  columns.lotLongNote && lot.long_on && `long ${formatDate(lot.long_on)}`]
                  .filter(Boolean).map((part) => ` · ${part}`).join("")}
              </span>
            </div>
          } />
        );
      })}
      {moneySign(summary.unallocated_quantity) > 0 && (
        <PickRow columns={columns} className="text-[13px]" head={<div className={indent}>Not in a lot</div>}
          anchor={lotAnchor(accountId, symbol)} label={`${symbol} not in a lot`}
          live={{ type: "position", id: positionId, values: { unallocated: summary.unallocated_quantity, value: unallocatedValue } }}
          values={notInLotCells(columns, summary.unallocated_quantity, unallocatedValue, currency)} />
      )}
      {more != null && (
        <tr><Td colSpan={span} className={cn(indent, "text-xs")}>
          <Link className={holdingLinkStyle} to={holdingPath(accountId, symbol)}>Every lot of {symbol}</Link>
        </Td></tr>
      )}
    </>
  );
}

function SymbolCell({ accountId, symbol, name, sub, opens = sub, linked, open, onToggle, pin, children }: {
  accountId: string;
  symbol: string;
  name: string | null | undefined;
  sub?: string;
  /** What the caret shows or hides, when not the sub-line. */
  opens?: string;
  linked: boolean;
  open?: boolean;
  onToggle?: () => void;
  /** The thread pinned to this holding, if any (#1341 2c). */
  pin?: string;
  children?: ReactNode;
}) {
  return (
    <div className="flex items-start">
      {onToggle ? <Caret open={!!open} label={`Show or hide ${symbol}'s ${opens ?? "details"}`} onClick={onToggle} />
        : <span className="mr-1 inline-block size-6 shrink-0" />}
      <div className="min-w-0">
        <TransactionPin threadId={pin} payee={symbol} />
        {linked ? <Link className={cn(holdingLinkStyle, "font-mono")} to={holdingPath(accountId, symbol)}>{symbol}</Link>
          : <span className="font-mono font-medium">{symbol}</span>}
        {(name || sub) && (
          <span className="ml-2 text-xs text-muted-foreground">{[name, sub].filter(Boolean).join(" · ")}</span>
        )}
        {children}
      </div>
    </div>
  );
}

const lotCount = (line: Line) =>
  line.open_lots ? `${line.open_lots} ${line.open_lots === 1 ? "lot" : "lots"}` : undefined;

/** The table: every row the scope and grouping call for. `accountPage`
 * shows one account's lines with no account or section headings. */
export function HoldingsTable({ data, columns: set, find, accountPage = false, shown }: {
  data: Portfolio;
  /** The column set, or a built-in's name. */
  columns: ColumnSet | BuiltInSet;
  find: string;
  accountPage?: boolean;
  /** What the table shows, sent with a picked holding (#1341 2c). */
  shown?: HoldingsShown;
}) {
  const columns = typeof set === "string" ? BUILT_IN_SETS[set] : set;
  shown ??= { columns: anchorColumns(columns.id) };
  // Full-width rows span the holding column and the set's.
  const span = columns.columns.length + 1;
  const pins = useHoldingPins(data.accounts.length > 0);
  /** One account's holding, picked from its line or a part row. */
  const accountHolding = (account: PortfolioAccount, line: Line, weight: Amount = line.weight_pct) => ({
    anchor: holdingAnchor(line.symbol, shown, { account: account.account_id }),
    label: `Holding · ${line.symbol} in ${account.name}`,
    live: line.position_id
      ? { type: "position", id: line.position_id, values: { ...shownFigures(line), weight } }
      : { type: "holding", id: `${account.account_id}|${line.symbol}`, values: { ...shownFigures(line), weight } },
    pin: pins?.get(holdingPinKey(line.symbol, account.account_id))?.id,
  });
  // What the Performance columns compare with, as the read answered it.
  const benchmark = data.benchmark;
  const hidden = phoneHidden(columns);
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const [collapsed, toggleAccount] = useCollapsedGroups(COLLAPSED_ACCOUNTS_KEY);
  const toggle = (key: string) => setOpen((current) => {
    const next = new Set(current);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    return next;
  });
  const q = find.trim().toLowerCase();
  const matches = (symbol: string, name: string | null | undefined) =>
    !q || symbol.toLowerCase().includes(q) || (name ?? "").toLowerCase().includes(q);
  const byId = new Map(data.accounts.map((a) => [a.account_id, a]));
  // The grouping the data was read for: while another grouping loads, the
  // page keeps showing this one.
  const groupBy: GroupBy = data.group_by;

  const lineRows = (account: PortfolioAccount) =>
    account.lines.map((line, index) => ({ line, index })).filter(({ line }) => matches(line.symbol, line.name)).map(({ line, index }) => {
      const key = `${account.account_id}:${index}:${line.symbol}`;
      const expandable = !!line.open_lots && line.position_id != null;
      const isOpen = expandable && open.has(key);
      const { pin, ...pick } = accountHolding(account, line);
      return (
        <Fragment key={key}>
          <PickRow columns={columns} values={holdingCells(columns, line, account.currency, benchmark)} {...pick} head={
            <SymbolCell accountId={account.account_id} symbol={line.symbol} name={line.name} sub={lotCount(line)}
              linked={!line.unpriceable} open={isOpen} onToggle={expandable ? () => toggle(key) : undefined} pin={pin}>
              <Flags line={line} />
              {line.in_transit && <Badge className="ml-2">{`${formatMoney(line.in_transit, { currency: account.currency })} in transit`}</Badge>}
            </SymbolCell>
          } />
          {isOpen && <LotRows positionId={line.position_id!} accountId={account.account_id} symbol={line.symbol}
            currency={account.currency} columns={columns} />}
        </Fragment>
      );
    });

  const accountRows = (account: PortfolioAccount) => {
    const shown = account.lines.some((line) => matches(line.symbol, line.name));
    if (q && !shown) return null;
    const shut = !accountPage && collapsed.has(account.account_id);
    const money = (value: string | null | undefined) => formatMoney(value, { currency: account.currency });
    const heading = (
      <span className="flex flex-wrap items-center gap-1.5">
        <Caret open={!shut} label={`Show or hide ${account.name}`} onClick={() => toggleAccount(account.account_id)} />
        <Link to={`/accounts/${account.account_id}`} className="font-semibold hover:underline">{account.name}</Link>
        <Badge>{investmentKindLabel(account.investment_kind)}</Badge>
        <Badge>{taxTreatmentLabel(account.tax_treatment)}</Badge>
        <span className="text-xs text-muted-foreground">
          {[
            account.source === "manual"
              ? "Entered in Purser"
              : account.feed_provider && `From ${providerName(account.feed_provider)}`,
            account.as_of && `as of ${formatDate(account.as_of)}`,
          ].filter(Boolean).join(" · ")}
        </span>
      </span>
    );
    return (
      <Fragment key={account.account_id}>
        {!accountPage && (
          <Pickable anchor={{ kind: "account", account_id: account.account_id }} label={`Account · ${account.name}`}>
            {needsPeriod(columns) ? (
              // The account's own figures for the period, cash included, in
              // the same columns as its holdings.
              <tr className="bg-muted/40">
                <Td className="py-2">{heading}</Td>
                {accountCells(columns, account, benchmark).map((value, i) => (
                  <Td key={i} className={cn(NUMERIC, "py-2 font-medium", hidden[i] && "hidden sm:table-cell")}>{value}</Td>
                ))}
              </tr>
            ) : (
              <tr className="bg-muted/40">
                <Td colSpan={span} className="py-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    {heading}
                    <span className="flex items-baseline gap-4 text-sm">
                      <GainText amount={account.unrealized_gain} pct={null} currency={account.currency} />
                      <strong className="font-semibold">{money(account.total)}</strong>
                    </span>
                  </div>
                </Td>
              </tr>
            )}
          </Pickable>
        )}
        {!shut && (
          <>
            {account.lines.length === 0 && !q && (
              <tr><Td colSpan={span} className="pl-10 text-sm text-muted-foreground">No holdings reported for this account yet.</Td></tr>
            )}
            {lineRows(account)}
            {!q && (
              <CellRow columns={columns} className="text-muted-foreground" head={<div className="pl-7">Cash</div>}
                values={cashCells(columns, account.cash, account.currency, account.cash_weight_pct)} />
            )}
            {!q && !!account.unvested?.length && (
              <tr><Td colSpan={span}>
                <UnvestedBlock accountId={account.account_id} currency={account.currency} awards={account.unvested} />
              </Td></tr>
            )}
          </>
        )}
      </Fragment>
    );
  };

  const holdingRows = (section: Section) =>
    section.holdings.filter((h) => matches(h.symbol, h.name)).map((holding) => {
      const key = `${section.key}:${holding.symbol}:${holding.currency}`;
      const isOpen = open.has(key);
      const holders = holding.account_ids.map((id) => byId.get(id)).filter((a): a is PortfolioAccount => !!a);
      const accounts = `${holders.length} ${holders.length === 1 ? "account" : "accounts"}`;
      const taxTreatment = groupBy === "tax_treatment" ? section.key : undefined;
      // By asset class: the part of the security counted here, else its
      // accounts, and where its mix came from. A pick is still the whole
      // holding (plan 2.3).
      const sub = groupBy === "asset_class"
        ? [holding.part_pct != null && Number(holding.part_pct) < 100 ? `${pctText(holding.part_pct)} of it` : accounts,
          mixFrom(holding)].filter(Boolean).join(" · ")
        : accounts;
      return (
        <Fragment key={key}>
          <PickRow columns={columns} values={holdingCells(columns, holding, holding.currency, benchmark)}
            anchor={holdingAnchor(holding.symbol, shown, { taxTreatment })}
            label={`Holding · ${holding.symbol} across ${accounts}`}
            live={{ type: "holding", id: key, values: { ...shownFigures(holding), weight: holding.weight_pct } }}
            head={
            <SymbolCell accountId={holding.account_ids[0]} symbol={holding.symbol} name={holding.name} sub={sub}
              opens={groupBy === "asset_class" ? `${accounts} in ${assetClassLabel(section.key)}` : accounts}
              linked open={isOpen} onToggle={() => toggle(key)} pin={pins?.get(holdingPinKey(holding.symbol))?.id}>
              <Flags line={holding} />
            </SymbolCell>
          } />
          {isOpen && holding.parts.map((part) => {
            const account = byId.get(part.account_id);
            // By asset class, the account line scaled to the part.
            const line = part.scaled ?? account?.lines[part.line];
            if (!account || !line) return null;
            const { pin, ...pick } = accountHolding(account, line, part.weight_pct);
            return (
              <PickRow columns={columns} key={`${key}:${part.account_id}:${part.line}`} className="text-[13px]" {...pick}
                values={holdingCells(columns, { ...line, weight_pct: part.weight_pct }, account.currency, benchmark)} head={
                  <div className="pl-10">
                    <TransactionPin threadId={pin} payee={`${line.symbol} in ${account.name}`} />
                    <Link className={holdingLinkStyle} to={holdingPath(account.account_id, line.symbol)}>{account.name}</Link>{" "}
                    <span className="text-xs text-muted-foreground">· {investmentKindLabel(account.investment_kind)}</span>
                  </div>
                } />
            );
          })}
        </Fragment>
      );
    });

  const sectionHead = (section: Section) => {
    const byClass = groupBy === "asset_class";
    const label = groupBy === "tax_treatment" ? taxTreatmentLabel(section.key)
      : byClass ? assetClassLabel(section.key) : investmentGroupLabel(section.key);
    const sub = groupBy === "tax_treatment"
      ? TAX_NOTES[section.key]
      : `${section.account_ids.length} ${section.account_ids.length === 1 ? "account" : "accounts"}`;
    return (
      <tr>
        <Th scope="rowgroup" colSpan={span} className="pt-5">
          <div className="flex items-baseline justify-between gap-2">
            <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              {byClass && (
                <span aria-hidden="true" className="mr-1.5 inline-block size-2.5 rounded-sm"
                  style={{ background: assetClassColor(section.key) }} />
              )}
              {label} <span className="font-normal normal-case tracking-normal">· {sub}</span>
            </span>
            <span className="text-sm font-semibold text-foreground">
              {section.total == null ? "Mixed currencies" : formatMoney(section.total, { currency: section.currency })}
            </span>
          </div>
        </Th>
      </tr>
    );
  };

  let body: ReactNode;
  if (accountPage) body = data.accounts.map(accountRows);
  else if (groupBy === "account") {
    body = data.sections.map((section) => (
      <Fragment key={section.key}>
        {data.sections.length > 1 && sectionHead(section)}
        {section.account_ids.map((id) => byId.get(id)).filter((a): a is PortfolioAccount => !!a).map(accountRows)}
      </Fragment>
    ));
  } else {
    body = data.sections.map((section) => (
      <Fragment key={section.key}>
        {groupBy !== "holding" && sectionHead(section)}
        {holdingRows(section)}
        {!q && section.cash != null && moneySign(section.cash) !== 0 && (
          // The Cash class: the accounts' cash, inside its total.
          <CellRow columns={columns} className="text-muted-foreground" head={<div className="pl-7">Cash in your accounts</div>}
            values={cashCells(columns, section.cash, section.currency)} />
        )}
      </Fragment>
    ));
  }
  const nothing = q && (accountPage || groupBy === "account"
    ? !data.accounts.some((a) => a.lines.some((line) => matches(line.symbol, line.name)))
    : !data.sections.some((s) => s.holdings.some((h) => matches(h.symbol, h.name))));

  return (
    <>
      <Table aria-label="Holdings" className="max-sm:[&_td]:px-1.5 max-sm:[&_th]:px-1.5">
        <thead>
          <tr>
            <Th scope="col">Holding</Th>
            {columns.columns.map((key, i) => (
              <Th key={key} scope="col" className={cn("text-right", hidden[i] && "hidden sm:table-cell")}>{headOf(key, benchmark?.symbol)}</Th>
            ))}
          </tr>
        </thead>
        <tbody>{body}</tbody>
      </Table>
      {nothing && <p className="px-2 py-4 text-sm text-muted-foreground">No holding matches.</p>}
    </>
  );
}

/** An investment account page's Holdings tab (#1343): its totals, then the
 * same table as the Investments page, scoped to the account, in any column
 * set (#1344: one with a period column shows the period chips), and an "as
 * of" day that re-values it (the period's end, shared with the account's
 * Performance tab). A hand-tracked account edits its positions behind "Edit
 * positions". */
export function AccountHoldings({ accountId, view: perf, onChange, onEditPositions, closed }: {
  accountId: string;
  view: PerformanceView;
  onChange: (change: Partial<PerformanceView>) => void;
  onEditPositions?: () => void;
  /** A closed account is read-only: no lot import. */
  closed?: boolean;
}) {
  const [view, setView] = useHoldingsView();
  const sets = useColumnSets();
  const columns = columnSetOf(view.columns, sets.saved);
  const period = needsPeriod(columns);
  const [find, setFind] = useState("");
  const [importing, setImporting] = useState<HTMLElement | null>(null);
  const today = useLedgerToday();
  const benchmark = perf.benchmarks ? perf.benchmarks[0] ?? "none" : undefined;
  const portfolio = useQuery(portfolioQuery({
    account: accountId,
    ...(period ? { period: perf.period, ...(benchmark ? { benchmark } : {}) } : {}),
    ...(perf.end ? { as_of: perf.end } : {}),
  }));
  const account = portfolio.data?.accounts[0];
  const money = (value: string | null | undefined) => formatMoney(value, { currency: account?.currency ?? "USD" });
  const tile = "rounded-lg bg-muted/50 px-3 py-2";
  const loading = portfolio.isPlaceholderData;
  return (
    <section aria-label="Holdings" className="space-y-4">
      {portfolio.error && <p className="text-sm text-destructive">Could not load the holdings: {portfolio.error.message}</p>}
      {!portfolio.data && !portfolio.error && <p className="text-sm text-muted-foreground">Loading holdings…</p>}
      {portfolio.data && account && (
        <>
          <div className={cn("grid grid-cols-1 gap-3 transition-opacity sm:grid-cols-3", loading && "opacity-50")}>
            <StatTile className={tile} label="Securities" value={money(account.market_value)} />
            <StatTile className={tile} label="Total gain" hint="on shares with a known cost"
              value={<GainText amount={account.unrealized_gain} pct={account.gain_pct} currency={account.currency} showPercentOnPhone />} />
            <StatTile className={tile} label="Cash" value={money(account.cash)} />
          </div>
          <div className="flex flex-wrap items-center gap-x-5 gap-y-2.5">
            <ColumnsControl choice={columns} sets={sets} onChoose={(next) => setView({ columns: next })} />
            {period && (
              <Segmented label="Period" options={PERIOD_OPTIONS} value={perf.period} onChange={(period) => onChange({ period })} />
            )}
            <span className="flex items-center gap-2 text-xs text-muted-foreground">
              <Label htmlFor="account-holdings-as-of" className="text-xs font-normal text-muted-foreground">As of</Label>
              <DateInput id="account-holdings-as-of" value={perf.end || portfolio.data.as_of} max={today}
                onCommit={(end) => onChange({ end: end === today ? "" : end })}
                className="h-8 w-auto bg-background text-foreground" />
            </span>
            <span className="ml-auto flex items-center gap-2">
              {onEditPositions && (
                <Button size="sm" variant="outline" onClick={onEditPositions}>Edit positions</Button>
              )}
              {!closed && (
                <Button size="sm" variant="outline" onClick={(event) => setImporting(event.currentTarget)}>Import lots</Button>
              )}
              <Input type="search" aria-label="Find a holding" placeholder="Find a holding" value={find}
                onChange={(e) => setFind(e.target.value)} className="w-48 bg-background" />
            </span>
          </div>
          {loading && period && (
            <p role="status" className="text-xs text-muted-foreground">Loading the period&apos;s figures…</p>
          )}
          <div aria-busy={loading || undefined}
            className={cn("rounded-lg border border-border bg-card p-2 transition-opacity sm:p-3", loading && "opacity-50")}>
            <HoldingsTable data={portfolio.data} columns={columns} find={find} accountPage shown={{
              columns: anchorColumns(columns.id), ...(period ? { period: perf.period, benchmarks: perf.benchmarks } : {}),
              asOf: perf.end || undefined,
            }} />
          </div>
          <SoldHoldings accountId={accountId} />
        </>
      )}
      {portfolio.data && !account && <p className="text-sm text-muted-foreground">No holdings reported for this account yet.</p>}
      {importing && <LotImportDialog accountId={accountId} trigger={importing} onClose={() => setImporting(null)} />}
    </section>
  );
}

/** The account's holdings that hold no shares today (#1324): a symbol the
 * feed no longer reports, a closed position. Each opens its holding page,
 * where its lots and closed lots stay. */
function SoldHoldings({ accountId }: { accountId: string }) {
  const [open, setOpen] = useState(false);
  const positions = useQuery({
    queryKey: ["positions", accountId, "sold"],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/positions", {
        params: { path: { account_id: accountId }, query: { include_closed: true } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const rows = positions.data ?? [];
  const held = new Set(rows.filter((row) => moneySign(row.quantity) > 0).map((row) => row.symbol));
  const sold = [...new Map(rows.filter((row) => !held.has(row.symbol)).map((row) => [row.symbol, row])).values()];
  if (sold.length === 0) return null;
  return (
    <div className="text-sm">
      <button type="button" className={holdingLinkStyle} aria-expanded={open} onClick={() => setOpen(!open)}>
        Sold holdings
      </button>
      {open && (
        <ul aria-label="Sold holdings" className="mt-2 flex flex-wrap gap-x-5 gap-y-1">
          {sold.map((row) => (
            <li key={row.symbol}>
              <Link className={cn(holdingLinkStyle, "font-mono")} to={holdingPath(accountId, row.symbol)}>{row.symbol}</Link>
              {row.name && <span className="ml-2 text-xs text-muted-foreground">{row.name}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
