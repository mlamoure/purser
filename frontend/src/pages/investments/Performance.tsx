import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Plus, X } from "lucide-react";
import { Link } from "react-router-dom";
import { holdingLinkStyle, holdingPath } from "../../components/HoldingLinks";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { StatTile } from "../../components/StatTile";
import { Menu, MenuContent, MenuItem, MenuTrigger } from "../../components/Menu";
import { DateInput } from "../../components/DateInput";
import { Button, Card, Label, Table, Td, Th } from "../../components/ui";
import { useLedgerToday } from "../../lib/clock";
import { formatDate } from "../../lib/dates";
import { assetClassColor, assetClassLabel, taxTreatmentLabel } from "../../lib/labels";
import { formatMoney, moneySign } from "../../lib/money";
import {
  BENCHMARK_COLORS,
  PERIOD_OPTIONS,
  TARGET_MIX,
  TARGET_MIX_NAME,
  targetMixText,
  benchmarkLabel,
  differenceText,
  growthText,
  performanceQuery,
  pointsText,
  rateText,
  toneClass,
  toneOf,
  percentText,
  addedText,
  benchmarkParam,
  viewQuery,
  type Breakdown,
  type Performance as PerformanceData,
  type PerformanceScope,
  type PerformanceView,
  type PerfRow,
  type Period,
} from "../../lib/performance";
import { cn } from "../../lib/utils";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { Hint } from "../../components/Tooltip";
import { priceStatusQuery } from "../../lib/prices";
import { isTicker } from "../../lib/symbols";
import { Rate, Unknown } from "../../components/PerformanceFigures";
import { LegendItem, PUT_IN_HINT, PUT_IN_LABEL } from "../../components/ChartLegend";
import { CHART_MODES, PerformanceChart, type ChartMode } from "./PerformanceChart";
import { Pickable } from "../../agent-ui/Pickable";
import { breakdownAnchor, figureAnchor, performanceChartAnchor } from "../../agent-ui/performanceAnchors";

/** A summary tile on the muted panel, its figure large. */
const TILE = "rounded-lg bg-muted/50 px-3.5 py-2.5";

/** Figures from the previous answer while the next one loads (a new
 * period, scope or benchmark): dimmed like the chart, and busy. */
const staleProps = (stale: boolean) => ({
  className: cn("transition-opacity", stale && "opacity-50"),
  "aria-busy": stale || undefined,
  "data-stale": stale || undefined,
});

const STEP_LABELS: Record<string, string> = {
  joined: "Accounts that joined or left tracking",
  added: "Money you added, less withdrawals",
  market: "Market gain",
  income: "Dividends and other income",
  fees: "Fees",
};

const BREAKDOWNS: { value: Breakdown; label: string }[] = [
  { value: "account", label: "By account" },
  { value: "holding", label: "By holding" },
  { value: "tax_treatment", label: "By tax type" },
  { value: "asset_class", label: "By asset class" },
];

/** The period chips, Custom with its two dates, and the dates the answer
 * covers. Custom with only an end date is the chosen period as of that day;
 * an as-of day set on the Holdings tab opens it with that date, so it shows
 * and can be cleared. */
function PeriodControls({ view, onChange, data, stale }: {
  view: PerformanceView;
  onChange: (change: Partial<PerformanceView>) => void;
  data: PerformanceData | undefined;
  stale: boolean;
}) {
  const today = useLedgerToday();
  const open = view.custom || !!view.start || !!view.end;
  return (
    <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2">
      <div className="flex flex-wrap items-center gap-1.5">
        <Segmented<Period | "">
          label="Period"
          options={PERIOD_OPTIONS}
          value={view.start ? "" : view.period}
          onChange={(period) => period && onChange({ period, start: "" })}
        />
        <Button size="sm" variant="outline" aria-pressed={open} className={cn("h-7 rounded-full", open && "border-primary text-primary")}
          onClick={() => onChange(open ? { custom: false, start: "", end: "" } : { custom: true })}>
          Custom
        </Button>
      </div>
      {open && (
        <span className="flex flex-wrap items-center gap-1.5 text-sm">
          <Label htmlFor="perf-from" className="sr-only">From</Label>
          <DateInput id="perf-from" className="h-8 w-auto" value={view.start} max={view.end || today}
            onCommit={(start) => onChange({ start })} />
          <span aria-hidden="true">to</span>
          <Label htmlFor="perf-to" className="sr-only">To</Label>
          <DateInput id="perf-to" className="h-8 w-auto" value={view.end} min={view.start || undefined} max={today}
            onCommit={(end) => onChange({ end })} />
        </span>
      )}
      {data && (
        <span {...staleProps(stale)}>
          <span className="text-xs text-muted-foreground">
            {formatDate(data.period.start)} – {formatDate(data.period.end)}
          </span>
        </span>
      )}
    </div>
  );
}

/** "Compare with": a chip per benchmark shown (up to two), removable, and
 * "+ Add" from the configured list (GET /prices/status), then, where a whole
 * scope is shown (`offerTarget`: the Performance tabs, never a holding's
 * page), "Your target mix" (decision 374). With `answers`, the target mix's
 * chip names its legs and today's target on hover once it has figures. */
export function BenchmarkChips({ shown, onChange, offerTarget = false, answers = [] }: {
  shown: string[];
  onChange: (benchmarks: string[]) => void;
  offerTarget?: boolean;
  answers?: PerformanceData["benchmarks"];
}) {
  const status = useQuery(priceStatusQuery);
  const options = [
    ...(status.data?.benchmarks ?? []).map((b) => b.symbol),
    ...(offerTarget ? [TARGET_MIX] : []),
  ].filter((s) => !shown.includes(s));
  const hint = (symbol: string) => {
    const answer = answers.find((b) => b.symbol === symbol);
    return symbol === TARGET_MIX && answer?.end_value != null ? targetMixText(answer) : null;
  };
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className="text-xs text-muted-foreground">Compare with</span>
      {shown.map((symbol, k) => (
        <span key={symbol} data-chip className="inline-flex items-center gap-1 rounded-md border border-border py-0.5 pl-2 pr-1 text-xs font-medium">
          <span aria-hidden="true" className="inline-block size-2 rounded-full" style={{ background: BENCHMARK_COLORS[k] }} />
          <Hint focusable text={hint(symbol)}><span>{benchmarkLabel(symbol)}</span></Hint>
          <button type="button" aria-label={`Stop comparing with ${symbol === TARGET_MIX ? TARGET_MIX_NAME : symbol}`}
            className="rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground"
            onClick={() => onChange(shown.filter((s) => s !== symbol))}>
            <X aria-hidden="true" className="size-3" />
          </button>
        </span>
      ))}
      {shown.length < 2 && options.length > 0 && (
        <Menu>
          <MenuTrigger asChild>
            <Button size="sm" variant="outline" className="h-7">
              <Plus aria-hidden="true" className="size-3.5" /> Add
            </Button>
          </MenuTrigger>
          <MenuContent>
            {options.map((symbol) => (
              <MenuItem key={symbol} onSelect={() => onChange([...shown, symbol])}>{benchmarkLabel(symbol)}</MenuItem>
            ))}
          </MenuContent>
        </Menu>
      )}
    </div>
  );
}

/** The three tiles, each a figure to ask about (decision 331). */
function Tiles({ data, shown, currency, stale, scope, view }: {
  data: PerformanceData;
  shown: PerformanceData["benchmarks"];
  currency: string;
  stale: boolean;
  scope: PerformanceScope;
  view: PerformanceView;
}) {
  const fig = data.figures;
  if (!fig) return null;
  const big = (node: ReactNode) => <span className="text-xl font-semibold">{node}</span>;
  const bench = shown[0];
  const diff = bench?.difference_points;
  const gain = formatMoney(fig.gain, { currency, signDisplay: "always" });
  return (
    <section aria-label="Summary" {...staleProps(stale)}>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
      <Pickable anchor={figureAnchor("your_gain", scope, view)} label={`Your gain · ${gain}`}>
        <StatTile className={TILE} label="Your gain" tone={toneOf(fig.gain)}
          value={big(gain)} hint={addedText(fig.money_added, currency)} />
      </Pickable>
      <Pickable anchor={figureAnchor("your_return", scope, view)} label={`Your return · ${rateText(fig.your_return)}`}>
        <StatTile className={TILE} label="Your return" tone={toneOf(fig.your_return.value)}
          value={big(fig.your_return.value == null ? <Unknown reason={fig.your_return.reason} /> : rateText(fig.your_return))}
          hint="on the money you had invested" />
      </Pickable>
      {bench ? (
        <Pickable anchor={figureAnchor("benchmark_return", scope, view)} label={`${benchmarkLabel(bench.symbol)} · ${rateText(bench.return)}`}>
          <StatTile className={TILE} label={benchmarkLabel(bench.symbol)}
            value={big(bench.return?.value == null ? <Unknown reason={bench.reason ?? bench.return?.reason} /> : rateText(bench.return))}
            hint={diff == null ? (bench.price_only ? "price only" : undefined) : differenceText(diff)} />
        </Pickable>
      ) : (
        <StatTile className={TILE} label="Against the market" value={big(<span className="text-muted-foreground">—</span>)}
          hint="add something to compare with" />
      )}
      </div>
    </section>
  );
}

/** What the target mix is, or why it has no figures (decision 374): its
 * legs and today's target once it has figures; no target for the scope (with
 * the way to the Allocation tab); a class with no ETF (an admin is sent to
 * Settings, Market data, anyone else to an admin); or a figure below the
 * scope. Every word is from the server's answer. */
function TargetMixNote({ bench, scopeName, onAllocation }: {
  bench: PerformanceData["benchmarks"][number] | undefined;
  scopeName: string;
  onAllocation?: () => void;
}) {
  const isAdmin = useIsAdmin();
  if (!bench) return null;
  const missing = (bench.legs ?? []).filter((leg) => leg.symbol == null).map((leg) => assetClassLabel(leg.class));
  const classes = missing.join(" and ");
  let text: ReactNode = null;
  if (bench.end_value != null) {
    text = <>{TARGET_MIX_NAME}: {targetMixText(bench)}.</>;
  } else if (bench.reason === "no_target") {
    text = (
      <>
        No target mix for {scopeName}.{" "}
        {onAllocation && (
          <button type="button" className="text-primary underline-offset-4 hover:underline" onClick={onAllocation}>
            Set one on the Allocation tab
          </button>
        )}
      </>
    );
  } else if (bench.reason === "no_class_benchmark") {
    text = isAdmin
      ? <>Set an ETF for {classes} in <Link to="/settings/market-data" className="text-primary underline-offset-4 hover:underline">Settings → Market data</Link>.</>
      : <>No ETF is set for {classes}: ask an admin to set one in Settings → Market data.</>;
  } else if (bench.reason === "scope_only") {
    text = <>{TARGET_MIX_NAME} compares a whole scope, not a row, a holding or a lot.</>;
  }
  if (!text) return null;
  return <p role="note" aria-label={TARGET_MIX_NAME} className="text-sm text-muted-foreground">{text}</p>;
}

/** "Where the change came from" (decision 344): the server's rows, which add
 * up to the cent, each with a bar in a waterfall. Only the bars' pixel
 * positions are numbers. */
function Steps({ data, currency, stale, scope, view }: {
  data: PerformanceData;
  currency: string;
  stale: boolean;
  scope: PerformanceScope;
  view: PerformanceView;
}) {
  const amounts = data.steps.map((s) => Number(s.amount));
  let run = 0;
  const spans = data.steps.map((s, i) => {
    const v = amounts[i];
    const base = s.kind === "start" || s.kind === "end";
    const lo = base ? 0 : v >= 0 ? run : run + v;
    run = base ? v : run + v;
    return { lo, hi: base ? v : lo + Math.abs(v), base };
  });
  const top = Math.max(1, ...spans.map((s) => s.hi)) * 1.02;
  const bottom = Math.min(0, ...spans.map((s) => s.lo));
  const scale = (x: number) => ((x - bottom) / (top - bottom)) * 1000;
  return (
    <Pickable anchor={breakdownAnchor("steps", scope, view)} label="Where the change came from">
    <Card role="region" aria-label="Where the change came from">
      <h2 className="mb-2.5 text-base font-semibold">Where the change came from</h2>
      <div {...staleProps(stale)}>
      <div className="space-y-2.5">
      {data.steps.map((s, i) => {
        const span = spans[i];
        const label = s.kind === "start" ? `Value on ${formatDate(data.period.opening_date)}`
          : s.kind === "end" ? `Value on ${formatDate(data.period.end)}` : STEP_LABELS[s.kind];
        const fill = span.base ? "var(--color-border)"
          : s.kind === "joined" || s.kind === "added" ? "var(--color-muted-foreground)"
            : amounts[i] >= 0 ? "var(--color-success)" : "var(--color-destructive)";
        return (
          <Pickable key={s.kind} anchor={breakdownAnchor("steps", scope, view, s.kind)}
            label={`${label} · ${formatMoney(s.amount, { currency, signDisplay: span.base ? "auto" : "always" })}`}>
          <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3.5 text-sm sm:grid-cols-[15rem_minmax(0,1fr)_8rem]">
            <span>{label}</span>
            <svg aria-hidden="true" viewBox="0 0 1000 14" preserveAspectRatio="none" className="hidden h-3.5 w-full rounded-sm bg-muted/70 sm:block">
              <rect x={scale(span.lo)} y={0} width={Math.max(scale(span.hi) - scale(span.lo), 3)} height={14} fill={fill} />
            </svg>
            <span className={cn("text-right tabular-nums", span.base ? "font-semibold" : "font-medium",
              (s.kind === "market" || s.kind === "income" || s.kind === "fees") && toneClass(s.amount))}>
              {formatMoney(s.amount, { currency, signDisplay: span.base ? "auto" : "always" })}
            </span>
          </div>
          </Pickable>
        );
      })}
      </div>
      </div>
    </Card>
    </Pickable>
  );
}

/** A breakdown row's name: an account opens its page; "Cash and other" is
 * what the holdings do not carry. */
function RowName({ row }: { row: PerfRow }) {
  if (row.kind === "account") {
    return (
      <>
        <Link to={`/accounts/${row.key}`} className="font-medium text-primary underline-offset-4 hover:underline">{row.name}</Link>
        {row.since && <span className="ml-2 text-xs text-muted-foreground">since {formatDate(row.since).replace(/ \d+,/, "")}</span>}
      </>
    );
  }
  if (row.kind === "holding") {
    // A ticker in monospace; a fund's description (no ticker) in the page's font.
    const mono = isTicker(row.key) && "font-mono";
    const symbol = row.account_id
      ? <Link to={holdingPath(row.account_id, row.key)} className={cn(holdingLinkStyle, mono)}>{row.key}</Link>
      : <span className={cn("font-medium", mono)}>{row.key}</span>;
    return (
      <>
        {symbol}
        {row.name !== row.key && <span className="ml-2 text-xs text-muted-foreground">{row.name}</span>}
      </>
    );
  }
  if (row.kind === "tax_treatment") return <span className="font-medium">{taxTreatmentLabel(row.key)}</span>;
  if (row.kind === "asset_class") {
    return (
      <span className="flex items-center gap-2 font-medium">
        <span aria-hidden="true" className="inline-block size-2.5 shrink-0 rounded-sm" style={{ background: assetClassColor(row.key) }} />
        {assetClassLabel(row.key)}
      </span>
    );
  }
  return <span className="text-muted-foreground">{row.name}</span>;
}

/** Wide-only columns: start value, money added and the points stay off a
 * phone, which keeps the gain, the return and the value. */
const WIDE = "hidden sm:table-cell";

function Added({ added, joined, currency }: { added: string; joined?: string; currency: string }) {
  const money = (v: string) => formatMoney(v, { currency, signDisplay: "always" });
  const hasJoined = joined != null && moneySign(joined) !== 0;
  return (
    <span className="text-muted-foreground">
      {moneySign(added) !== 0 ? money(added) : !hasJoined && "—"}
      {hasJoined && (
        <span className="block text-xs">{money(joined)} {moneySign(joined) > 0 ? "joined" : "left"}</span>
      )}
    </span>
  );
}

/** A row's name as the agent is told it. */
const rowLabel = (row: PerfRow) =>
  row.kind === "tax_treatment" ? taxTreatmentLabel(row.key) : row.kind === "asset_class" ? assetClassLabel(row.key) : row.name;

/** A row with no return of its own to compare: "Cash and other", and by
 * asset class the Cash row, which carries the scope's residual (#1345). */
const uncompared = (row: PerfRow) => row.kind === "other" || (row.kind === "asset_class" && row.key === "cash");

/** "Who did the work": the period's figures by account, by holding, by tax
 * type or by asset class, each row its own (rounded on its own), the total
 * the scope's. */
function BreakdownCard({ scope, view, main, stale, by, onBy, options, currency }: {
  scope: PerformanceScope;
  view: PerformanceView;
  main: PerformanceData;
  stale: boolean;
  by: Breakdown;
  onBy: (by: Breakdown) => void;
  options: Breakdown[];
  currency: string;
}) {
  const rows = useQuery({
    ...performanceQuery({
      ...scope,
      period: view.period,
      ...(view.start ? { start: view.start } : {}),
      ...(view.end ? { end: view.end } : {}),
      ...benchmarkParam(view.benchmarks, 1),
      breakdown: by,
    }),
    placeholderData: undefined,
  });
  const money = (v: string | null | undefined) => formatMoney(v, { currency });
  const gain = (v: string | null | undefined) => <span className={toneClass(v)}>{formatMoney(v, { currency, signDisplay: "always" })}</span>;
  const bench = main.benchmarks[0] ?? null;
  const showVs = bench != null;
  const blend = bench?.symbol === TARGET_MIX;
  const vs = (points: string | null | undefined, reason?: string | null) =>
    !showVs ? <span className="text-muted-foreground">—</span>
      : points == null ? <Unknown reason={reason ?? bench?.reason} />
        : <span className={cn("whitespace-nowrap", toneClass(points))}>{pointsText(points)}</span>;
  const fig = main.figures;
  const NUM = "text-right tabular-nums";
  const byLabel = BREAKDOWNS.find((b) => b.value === by)?.label ?? "Breakdown";
  return (
    <Pickable anchor={breakdownAnchor(by, scope, view)} label={`Who did the work · ${byLabel}`}>
    <Card role="region" aria-label="Breakdown" className="px-2 pt-4 sm:px-3">
      <div className="mx-2 mb-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold">Who did the work</h2>
        {options.length > 1 && (
          <Segmented label="Breakdown" options={BREAKDOWNS.filter((b) => options.includes(b.value))} value={by} onChange={onBy} />
        )}
      </div>
      <Table aria-label="Who did the work" className="max-sm:[&_td]:px-1.5 max-sm:[&_th]:px-1.5">
        <thead>
          <tr>
            <Th scope="col">Name</Th>
            <Th scope="col" className={cn(NUM, WIDE)}>Start value</Th>
            <Th scope="col" className={cn(NUM, WIDE)}>You added</Th>
            <Th scope="col" className={NUM}>Gain</Th>
            <Th scope="col" className={NUM}>Your return</Th>
            <Th scope="col" className={cn(NUM, WIDE)}>{bench ? `vs ${bench.symbol === TARGET_MIX ? TARGET_MIX_NAME : bench.symbol}` : "vs benchmark"}</Th>
            <Th scope="col" className={NUM}>Value now</Th>
          </tr>
        </thead>
        <tbody>
          {!rows.data && (
            <tr><Td colSpan={7}>
              <QueryState query={rows} what={by === "holding" ? "the holdings" : "the breakdown"} />
            </Td></tr>
          )}
          {rows.data?.rows.map((row) => (
            <Pickable key={`${row.kind}:${row.key}`} anchor={breakdownAnchor(by, scope, view, row.key)}
              label={`${rowLabel(row)} · ${byLabel}`}>
            <tr className="hover:bg-muted/50">
              <Td><RowName row={row} /></Td>
              <Td className={cn(NUM, WIDE)}>{money(row.start_value)}</Td>
              <Td className={cn(NUM, WIDE)}><Added added={row.money_added} joined={row.joined} currency={currency} /></Td>
              <Td className={NUM}>{gain(row.gain)}</Td>
              <Td className={NUM}><Rate rate={row.return} short reason={row.reason} /></Td>
              <Td className={cn(NUM, WIDE)}>
                {uncompared(row) ? "" : blend ? <span className="text-muted-foreground">—</span>
                  : vs(row.vs_benchmark_points, row.reason)}
              </Td>
              <Td className={NUM}>{money(row.end_value)}</Td>
            </tr>
            </Pickable>
          ))}
        </tbody>
        {fig && (
          <tfoot {...staleProps(stale)}>
            <tr className="font-semibold">
              <Td>Total</Td>
              <Td className={cn(NUM, WIDE)}>{money(fig.start_value)}</Td>
              <Td className={cn(NUM, WIDE)}><Added added={fig.money_added} joined={fig.joined} currency={currency} /></Td>
              <Td className={NUM}>{gain(fig.gain)}</Td>
              <Td className={NUM}><Rate rate={fig.your_return} short /></Td>
              <Td className={cn(NUM, WIDE)}>{vs(bench?.difference_points)}</Td>
              <Td className={NUM}>{money(fig.end_value)}</Td>
            </tr>
          </tfoot>
        )}
      </Table>
      {blend && (
        <p role="note" className="mx-2 mt-2 text-xs text-muted-foreground">
          The target mix compares the whole scope, not each row.
        </p>
      )}
    </Card>
    </Pickable>
  );
}

/** The Investments page's Performance tab (#1344, decision 346): the period
 * (chips, or Custom), the three tiles, the Value | Growth % chart with the
 * benchmarks, where the change came from, and who did the work. Every
 * figure, difference and percent comes from GET /investments/performance;
 * the page only formats. An account page shows the same tab for its
 * account, broken down by holding or asset class (`breakdowns`; the first opens).
 * "Your target mix" is offered here (decision 374): `scopeName` names the
 * scope when it has no target, and `onAllocation` opens its Allocation tab. */
export function PerformanceTab({ scope, view, onChange, currency = "USD", breakdowns = ["account", "holding", "tax_treatment", "asset_class"], scopeName = "this scope", onAllocation }: {
  scope: PerformanceScope;
  view: PerformanceView;
  onChange: (change: Partial<PerformanceView>) => void;
  currency?: string;
  breakdowns?: Breakdown[];
  scopeName?: string;
  onAllocation?: () => void;
}) {
  const [mode, setMode] = useState<ChartMode>("value");
  const [by, setBy] = useState<Breakdown>(breakdowns[0]);
  const main = useQuery(viewQuery(scope, view));
  const data = main.data;
  const stale = main.isPlaceholderData;
  const shown = data?.benchmarks ?? [];
  const chosen = view.benchmarks ?? shown.map((b) => b.symbol);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2.5">
        <PeriodControls view={view} onChange={onChange} data={data} stale={stale} />
        <BenchmarkChips shown={chosen} onChange={(benchmarks) => onChange({ benchmarks })} offerTarget answers={shown} />
      </div>
      <QueryState query={main} what="performance">
        {(perf) => (
          <>
            <Tiles data={perf} shown={shown} currency={currency} stale={stale} scope={scope} view={view} />
            <TargetMixNote bench={shown.find((b) => b.symbol === TARGET_MIX)} scopeName={scopeName} onAllocation={onAllocation} />
            <Pickable
              anchor={performanceChartAnchor(scope, perf.period, view.benchmarks, mode, [
                "your investments",
                ...shown.map((b) => b.symbol),
                ...(mode === "value" ? ["starting value plus money added"] : []),
              ])}
              label={`Chart · Performance · ${mode === "value" ? "Value" : "Growth %"}`}
            >
            <Card role="region" aria-label="Chart" className="space-y-1">
              <PerformanceChart
                data={perf}
                mode={mode}
                currency={currency}
                stale={stale}
                label={mode === "value"
                  ? "Your investments' value against the starting value plus money added and the benchmarks"
                  : "Growth of your investments and the benchmarks"}
                heading={
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                      <LegendItem color="var(--color-primary)">
                        Your investments{mode === "growth" && perf.figures?.investment_return.value != null
                          ? ` ${percentText(perf.figures.investment_return.value)}` : ""}
                      </LegendItem>
                      {shown.map((b, k) => {
                        // A benchmark with no figures draws no line, so it has no legend entry;
                        // the others keep their own colour (its index).
                        if (b.end_value == null) return null;
                        const growth = perf.series.at(-1)?.benchmarks[k]?.[1];
                        return (
                          <LegendItem
                            key={b.symbol}
                            color={BENCHMARK_COLORS[k]}
                            hint={mode === "value" ? `What the same deposits, on the same days, would be worth in ${benchmarkLabel(b.symbol)}.` : undefined}
                          >
                            {benchmarkLabel(b.symbol)}
                            {mode === "value" ? ", same deposits" : growth != null ? ` ${growthText(growth)}` : ""}
                          </LegendItem>
                        );
                      })}
                      {mode === "value" && <LegendItem color="var(--color-muted-foreground)" dashed hint={PUT_IN_HINT}>{PUT_IN_LABEL}</LegendItem>}
                    </div>
                    <Segmented label="Chart" options={CHART_MODES} value={mode} onChange={setMode} />
                  </div>
                }
                height={260}
              />
            </Card>
            </Pickable>
            <Steps data={perf} currency={currency} stale={stale} scope={scope} view={view} />
            <BreakdownCard scope={scope} view={view} main={perf} stale={stale} by={by} onBy={setBy} options={breakdowns} currency={currency} />
          </>
        )}
      </QueryState>
    </div>
  );
}
