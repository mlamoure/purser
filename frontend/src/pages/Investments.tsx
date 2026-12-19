import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import {
  ColumnsControl,
  GROUP_BY_OPTIONS,
  HoldingsTable,
  portfolioQuery,
  useHoldingsView,
} from "../components/HoldingsTable";
import { Menu, MenuContent, MenuItem, MenuTrigger } from "../components/Menu";
import { PageHeader } from "../components/PageHeader";
import { QueryState } from "../components/QueryState";
import { Segmented } from "../components/Segmented";
import { StatTile } from "../components/StatTile";
import { DateInput } from "../components/DateInput";
import { Button, Card, Input, Label } from "../components/ui";
import { useLedgerToday } from "../lib/clock";
import { INVESTMENT_GROUP_LABELS, type InvestmentGroup } from "../lib/labels";
import { anchorColumns, columnSetOf, needsPeriod, useColumnSets } from "../lib/holdingColumns";
import { formatMoney } from "../lib/money";
import { cn } from "../lib/utils";
import type { PerformanceView } from "../lib/performance";
import { AllocationTab } from "./investments/Allocation";
import { PerformanceTab } from "./investments/Performance";
import { TaxTab } from "./investments/Tax";
import { ValueHero } from "./investments/ValueHero";
import { useAgentPageFilters } from "../agent-ui/AgentProvider";
import { performanceFilters } from "../agent-ui/performanceAnchors";

/** A totals tile: a StatTile on the muted panel (#829). */
const TILE = "rounded-lg bg-muted/50 px-3 py-2";

const scopeLabel = (scope: InvestmentGroup | "all") =>
  scope === "all" ? "All accounts" : `${INVESTMENT_GROUP_LABELS[scope]} accounts`;

type Tab = "holdings" | "performance" | "allocation" | "tax";

const TABS: { value: Tab; label: string }[] = [
  { value: "holdings", label: "Holdings" },
  { value: "performance", label: "Performance" },
  { value: "allocation", label: "Allocation" },
  { value: "tax", label: "Tax" },
];

/** Investments (#1343, decision 338): every brokerage account's holdings
 * for a scope (all accounts, or one account group), under tabs: Holdings,
 * under the value hero, Performance (#1344), Allocation (#1345) and Tax
 * (#1346, the taxable accounts in the scope; its year in the address).
 * The scope, the grouping, the column set (a built-in or one saved in this
 * browser, #1347) and the period are remembered in this browser; the tab is in the address. Every figure comes from the
 * server; this only formats. */
export default function Investments() {
  const [view, setView] = useHoldingsView();
  const sets = useColumnSets();
  const columns = columnSetOf(view.columns, sets.saved);
  const period = needsPeriod(columns);
  const [params, setParams] = useSearchParams();
  const asked = params.get("tab");
  const tab: Tab = asked === "performance" || asked === "allocation" || asked === "tax" ? asked : "holdings";
  const chooseTab = (next: Tab) =>
    setParams((current) => {
      const address = new URLSearchParams(current);
      if (next === "holdings") address.delete("tab");
      else address.set("tab", next);
      if (next !== "tax") address.delete("year");
      return address;
    }, { replace: true });
  // The Tax tab's year, in the address; none is this year.
  const taxYear = Number(params.get("year")) || undefined;
  const chooseYear = (year: number) =>
    setParams((current) => {
      const address = new URLSearchParams(current);
      address.set("year", String(year));
      return address;
    }, { replace: true });
  const [find, setFind] = useState("");
  const [unused, setUnused] = useState<string | null>(null);
  // The period is remembered; the custom dates, the "as of" day (the
  // period's end) and the benchmarks last for the visit.
  const [perf, setPerf] = useState<Omit<PerformanceView, "period">>({ start: "", end: "", custom: false, benchmarks: null });
  const perfView: PerformanceView = { ...perf, period: view.period };
  const changePerf = (change: Partial<PerformanceView>) => {
    const { period, ...rest } = change;
    if (period) setView({ period });
    setPerf((current) => ({ ...current, ...rest }));
  };
  const today = useLedgerToday();
  // A remembered group no open account uses any more reads as every account.
  const scope = view.scope === unused ? "all" : view.scope;
  const perfScope = scope === "all" ? {} : { group: scope };
  // The first benchmark chosen, "none" when every chip was removed, else
  // the server's default.
  const benchmark = perf.benchmarks ? perf.benchmarks[0] ?? "none" : undefined;
  const portfolio = useQuery(portfolioQuery({
    ...perfScope,
    group_by: view.groupBy,
    ...(period ? { period: view.period, ...(benchmark ? { benchmark } : {}) } : {}),
    ...(perf.end ? { as_of: perf.end } : {}),
  }));
  // What the agent is told the page shows (decision 331).
  useAgentPageFilters(performanceFilters({
    scope: perfScope,
    view: perfView,
    columns: tab === "holdings" ? anchorColumns(columns.id) : undefined,
    extra: tab === "holdings"
      ? { tab, group_by: view.groupBy }
      : tab === "tax" && taxYear ? { tab, year: String(taxYear) } : { tab },
  }));
  const groups = portfolio.data?.groups ?? [];
  if (portfolio.data && !portfolio.isPlaceholderData && scope !== "all" && !groups.includes(scope)) setUnused(scope);
  const accounts = portfolio.data?.accounts.length ?? 0;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Investments"
        subtitle={portfolio.data && `${accounts} ${accounts === 1 ? "account" : "accounts"}`}
        actions={groups.length > 1 && (
          <Menu>
            <MenuTrigger asChild>
              <Button variant="outline" size="sm" className="h-9">
                {scopeLabel(scope)}
                <ChevronDown aria-hidden="true" className="h-3.5 w-3.5 text-muted-foreground" />
              </Button>
            </MenuTrigger>
            <MenuContent>
              {(["all", ...groups] as const).map((option) => (
                <MenuItem key={option} role="menuitemradio" aria-checked={option === scope}
                  onSelect={() => setView({ scope: option })} className={cn(option === scope && "font-semibold")}>
                  {option === "all" ? "All accounts" : INVESTMENT_GROUP_LABELS[option]}
                </MenuItem>
              ))}
            </MenuContent>
          </Menu>
        )}
      />
      {tab === "holdings" && portfolio.data && (portfolio.data.accounts.length > 0 || portfolio.data.groups.length > 0) && (
        <ValueHero scope={perfScope} view={perfView} onPeriod={(period) => setView({ period })} />
      )}
      <div className="flex gap-1 border-b border-border" role="tablist" aria-label="Investments">
        {TABS.map((t) => (
          <button key={t.value} type="button" role="tab" id={`investments-${t.value}-tab`} aria-selected={t.value === tab}
            aria-controls="investments-tab-panel" onClick={() => chooseTab(t.value)}
            className={cn(
              "-mb-px border-b-2 border-transparent px-3 py-2 text-sm font-medium text-muted-foreground hover:text-foreground",
              t.value === tab && "border-primary text-foreground",
            )}>
            {t.label}
          </button>
        ))}
      </div>
      <div role="tabpanel" id="investments-tab-panel" aria-labelledby={`investments-${tab}-tab`} className="space-y-6">
      {tab === "performance" && (
        <QueryState
          query={portfolio}
          what="the accounts"
          isEmpty={(data) => data.accounts.length === 0 && data.groups.length === 0}
          empty="No brokerage accounts yet."
        >
          {() => (
            <PerformanceTab scope={perfScope} view={perfView} onChange={changePerf}
              scopeName={scopeLabel(scope)} onAllocation={() => chooseTab("allocation")} />
          )}
        </QueryState>
      )}
      {tab === "allocation" && (
        <QueryState
          query={portfolio}
          what="the accounts"
          isEmpty={(data) => data.accounts.length === 0 && data.groups.length === 0}
          empty="No brokerage accounts yet."
        >
          {() => (
            <AllocationTab scope={perfScope} view={perfView} onChange={changePerf}
              location={view.location} onLocation={(location) => setView({ location })} />
          )}
        </QueryState>
      )}
      {tab === "tax" && (
        <QueryState
          query={portfolio}
          what="the accounts"
          isEmpty={(data) => data.accounts.length === 0 && data.groups.length === 0}
          empty="No brokerage accounts yet."
        >
          {() => <TaxTab scope={perfScope} year={taxYear} onYear={chooseYear} />}
        </QueryState>
      )}
      {tab === "holdings" && (
      <QueryState
        query={portfolio}
        what="holdings"
        isEmpty={(data) => data.accounts.length === 0 && data.groups.length === 0}
        empty="No brokerage accounts yet."
      >
        {(data) => (
          <>
            <section aria-label="Totals" className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              {data.totals.map((t) => {
                const suffix = data.totals.length > 1 ? ` (${t.currency})` : "";
                const money = (v: string | null) => formatMoney(v, { currency: t.currency });
                return (
                  <div key={t.currency} className="contents">
                    <StatTile className={TILE} label={`Securities${suffix}`} value={money(t.market_value)} />
                    <StatTile className={TILE} label={`Cash${suffix}`} value={money(t.cash)} />
                    <StatTile className={TILE} label={`Total${suffix}`} value={money(t.total)} />
                  </div>
                );
              })}
            </section>
            {(data.stale_price > 0 || data.no_price > 0) && (
              <p className="text-sm" role="note">
                {data.stale_price > 0 && `${data.stale_price} holding(s) with a stale price. `}
                {data.no_price > 0 && `${data.no_price} holding(s) with no price. `}
                Prices come from the provider in{" "}
                <Link to="/settings/market-data" className="underline">
                  Settings, Market data
                </Link>
                , or are entered by hand.
              </p>
            )}
            <div className="flex flex-wrap items-center gap-x-5 gap-y-2.5">
              <span className="flex items-center gap-2 text-xs text-muted-foreground">
                Group by
                <Segmented label="Group by" options={GROUP_BY_OPTIONS} value={view.groupBy}
                  onChange={(groupBy) => setView({ groupBy })} />
              </span>
              <ColumnsControl choice={columns} sets={sets} onChoose={(choice) => setView({ columns: choice })} />
              <span className="flex items-center gap-2 text-xs text-muted-foreground">
                <Label htmlFor="holdings-as-of" className="text-xs font-normal text-muted-foreground">As of</Label>
                <DateInput id="holdings-as-of" value={perf.end || data.as_of} max={today}
                  onCommit={(end) => changePerf({ end: end === today ? "" : end })}
                  className="h-8 w-auto bg-background text-foreground" />
              </span>
              <Input type="search" aria-label="Find a holding" placeholder="Find a holding" value={find}
                onChange={(e) => setFind(e.target.value)} className="ml-auto w-48 bg-background" />
            </div>
            {/* The next read (another period, grouping or as-of day) is
                loading: the table on screen is the last one's, dimmed. */}
            {portfolio.isPlaceholderData && period && (
              <p role="status" className="text-xs text-muted-foreground">Loading the period&apos;s figures…</p>
            )}
            <Card role="region" aria-label="Holdings" aria-busy={portfolio.isPlaceholderData || undefined}
              className={cn("p-2 transition-opacity sm:p-3", portfolio.isPlaceholderData && "opacity-50")}>
              <HoldingsTable data={data} columns={columns} find={find} shown={{
                ...perfScope, columns: anchorColumns(columns.id),
                ...(period ? { period: view.period, benchmarks: perf.benchmarks } : {}), asOf: perf.end || undefined,
              }} />
            </Card>
          </>
        )}
      </QueryState>
      )}
      </div>
    </div>
  );
}
