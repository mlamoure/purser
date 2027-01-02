import { Fragment, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronRight } from "lucide-react";
import { Link } from "react-router-dom";
import { AssetMixBar } from "../../components/AssetMixBar";
import { AssetMixChart } from "../../components/AssetMixChart";
import { DateInput } from "../../components/DateInput";
import { holdingLinkStyle, holdingPath, pctText } from "../../components/HoldingLinks";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { Button, Card, Label, Table, Td, Th } from "../../components/ui";
import { useAgentUi } from "../../agent-ui/AgentProvider";
import { allocationAnchor, assetMixChartAnchor, classifyItems } from "../../agent-ui/allocationAnchors";
import { Pickable } from "../../agent-ui/Pickable";
import {
  allocationHistoryQuery,
  allocationQuery,
  percentInput,
  storedMix,
  type Allocation,
  type AllocationScope,
  type MixClass,
  type MixPart,
} from "../../lib/allocation";
import { useLedgerToday } from "../../lib/clock";
import { assetClassColor, assetClassLabel, investmentGroupLabel, MIX_CLASSES, taxTreatmentLabel } from "../../lib/labels";
import { formatMoney } from "../../lib/money";
import { isTicker } from "../../lib/symbols";
import { PERIOD_OPTIONS, type Period, type PerformanceView } from "../../lib/performance";
import { cn } from "../../lib/utils";
import { ClassifyDialog } from "./ClassifyDialog";
import { TargetDialog } from "./TargetDialog";

/** Where the location grid's columns come from: tax types or account groups. */
export type LocationBy = "tax_treatment" | "group";

const LOCATION_OPTIONS: { value: LocationBy; label: string }[] = [
  { value: "tax_treatment", label: "By tax type" },
  { value: "group", label: "By account group" },
];

/** What the cards were read for, which each pick names (decision 331): the
 * scope and the "as of" day. */
type Asked = { scope: AllocationScope; asOf?: string };

/** The change request "Have Agent classify them" opens with. */
export const CLASSIFY_REQUEST = "Classify these from each fund's fact sheet.";

/** How many "Classify <symbol>" buttons the Unclassified card shows. */
const CLASSIFY_BUTTONS = 6;

const NUM = "text-right tabular-nums";

/** A share the server sends at one place: "54.0" -> "54.0%". */
const shareText = (share: string | null | undefined) => (share == null ? "—" : `${share}%`);

const holdingsText = (n: number) => `${n} ${n === 1 ? "holding" : "holdings"}`;

/** "+3.2 pts · +$12,400.00": a class's drift from the scope's target
 * (decision 373), the server's points and dollars in neutral text. Never a
 * tone, a colour or a word that says what to do: drift is a number. */
function driftText(c: MixClass, currency: string): string {
  if (c.drift_points == null && c.drift_value == null) return "—";
  // "always" signs a non-zero amount and leaves zero unsigned.
  const dollars = c.drift_value == null ? null : formatMoney(c.drift_value, { currency, signDisplay: "always" });
  return [driftPoints(c.drift_points), dollars].filter(Boolean).join(" · ");
}

/** "+3.2 pts", "-6.0 pts", "0.0 pts": the server's points, signed. */
function driftPoints(points: string | null | undefined): string | null {
  if (points == null) return null;
  return `${points.startsWith("-") || /^0(\.0+)?$/.test(points) ? points : `+${points}`} pts`;
}

/** At phone width the Target and Drift columns are hidden; the class's cell
 * carries them on a second line instead, so a drift is seen without
 * scrolling sideways. */
const WIDE_ONLY = "hidden sm:table-cell";

const Swatch = ({ assetClass }: { assetClass: string }) => (
  <span aria-hidden="true" className="inline-block size-2.5 shrink-0 rounded-sm" style={{ background: assetClassColor(assetClass) }} />
);

type Classifying = { symbol: string; name: string | null; trigger: HTMLElement };

/** Where a part's mix came from, under "From". A stored mix or a crypto
 * symbol opens the Classify dialog; an unclassified holding offers it. */
function From({ part, onClassify }: { part: MixPart; onClassify: (trigger: HTMLElement) => void }) {
  if (part.source === "cash" || part.symbol == null) return <span className="text-muted-foreground">account cash</span>;
  const words = part.source === "set" ? (part.origin === "agent" ? "set by your agent" : "set by you")
    : part.source === "crypto" ? "crypto" : null;
  return (
    <button type="button" className={cn("text-left underline-offset-4 hover:underline", words ? "text-muted-foreground" : "text-primary")}
      aria-label={words ? `${words}: classify ${part.symbol}` : `Classify ${part.symbol}`}
      onClick={(event) => onClassify(event.currentTarget)}>
      {words ?? "Classify"}
    </button>
  );
}

/** "Your asset mix": the bar, then each class with its value, share and
 * holding count, opening to the holdings behind it. */
function MixCard({ data, asked, currency, stale, open, onToggle, onClassify, onTarget }: {
  data: Allocation;
  asked: Asked;
  currency: string;
  stale: boolean;
  open: Record<string, boolean>;
  onToggle: (assetClass: string) => void;
  onClassify: (part: MixPart, trigger: HTMLElement) => void;
  /** Opens the target dialog; absent where no target can be set (a tax type,
   * a past day, a closed account). */
  onTarget?: (trigger: HTMLElement) => void;
}) {
  const money = (v: string) => formatMoney(v, { currency });
  const target = data.target ?? null;
  return (
    <Pickable anchor={allocationAnchor("mix", asked.scope, asked.asOf)} label="Asset mix">
    <Card role="region" aria-label="Asset mix" aria-busy={stale || undefined}
      className={cn("space-y-3.5 px-2 pt-4 transition-opacity sm:px-3", stale && "opacity-50")}>
      <div className="mx-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold">Your asset mix</h2>
        {onTarget && (
          <Button type="button" variant="ghost" size="sm" className="text-muted-foreground"
            onClick={(event) => onTarget(event.currentTarget)}>
            {target ? "Edit target" : "Set a target"}
          </Button>
        )}
      </div>
      <AssetMixBar classes={data.classes} className="mx-2 block h-7 w-[calc(100%-1rem)] overflow-hidden rounded-md" />
      {target && (
        <div className="mx-2 space-y-1">
          <p className="text-xs text-muted-foreground">
            Target · set by {target.origin === "agent" ? "your agent" : "you"}
          </p>
          {/* The stored target itself, to its four places. */}
          <AssetMixBar label="Target"
            classes={MIX_CLASSES.flatMap((c) => {
              const share = target.mix?.[c];
              return share && Number(share) > 0 ? [{ class: c, bar_share: percentInput(share) }] : [];
            })}
            className="block h-2.5 w-full overflow-hidden rounded-sm" />
          {data.classes.some((c) => c.class === "unclassified") && (
            <p className="text-xs text-muted-foreground">Unclassified has no target</p>
          )}
        </div>
      )}
      <Table aria-label="Asset mix">
        <thead>
          <tr>
            <Th scope="col">Asset class</Th>
            <Th scope="col" className={NUM}>Value</Th>
            <Th scope="col" className={NUM}>Share</Th>
            {target && <Th scope="col" className={cn(NUM, WIDE_ONLY)}>Target</Th>}
            {target && <Th scope="col" className={cn(NUM, WIDE_ONLY)}>Drift</Th>}
            <Th scope="col">From</Th>
          </tr>
        </thead>
        <tbody>
          {data.classes.map((c) => {
            const shown = !!open[c.class];
            const label = assetClassLabel(c.class);
            return (
              <Fragment key={c.class}>
                <Pickable anchor={allocationAnchor("mix", asked.scope, asked.asOf, { asset_class: c.class })}
                  label={`${label} · ${money(c.value)}`}>
                <tr id={`allocation-${c.class}`} className="hover:bg-muted/50">
                  <Td>
                    {c.parts.length === 0 ? (
                      // A class the target names that nothing is in: nothing to open.
                      <span className="flex items-center gap-2 pl-6 font-medium"><Swatch assetClass={c.class} />{label}</span>
                    ) : (
                      <button type="button" aria-expanded={shown} onClick={() => onToggle(c.class)}
                        className="flex items-center gap-2 font-medium">
                        {shown
                          ? <ChevronDown aria-hidden="true" className="size-4 text-muted-foreground" />
                          : <ChevronRight aria-hidden="true" className="size-4 text-muted-foreground" />}
                        <Swatch assetClass={c.class} />
                        {label}
                      </button>
                    )}
                    {target && c.target_share != null && (
                      <span className="block pl-10 text-xs text-muted-foreground sm:hidden">
                        {[`Target ${shareText(c.target_share)}`, driftPoints(c.drift_points)].filter(Boolean).join(" · ")}
                      </span>
                    )}
                  </Td>
                  <Td className={cn(NUM, "font-semibold")}>{money(c.value)}</Td>
                  <Td className={cn(NUM, "font-semibold")}>{shareText(c.share)}</Td>
                  {target && <Td className={cn(NUM, WIDE_ONLY)}>{shareText(c.target_share)}</Td>}
                  {target && <Td className={cn(NUM, WIDE_ONLY, "whitespace-nowrap")} data-testid="drift">{driftText(c, currency)}</Td>}
                  <Td className="text-muted-foreground">{holdingsText(c.holdings)}</Td>
                </tr>
                </Pickable>
                {shown && c.parts.map((part) => (
                  <tr key={`${c.class}:${part.symbol ?? ""}`} aria-label={`${part.symbol ?? "Cash"} in ${label}`}>
                    <Td className="pl-10">
                      {part.symbol == null ? <span className="font-medium">Cash</span>
                        : part.account_id
                          ? <Link to={holdingPath(part.account_id, part.symbol)} className={cn(holdingLinkStyle, isTicker(part.symbol) && "font-mono")}>{part.symbol}</Link>
                          : <span className={cn("font-medium", isTicker(part.symbol) && "font-mono")}>{part.symbol}</span>}
                      <span className="ml-2 text-xs text-muted-foreground">
                        {part.symbol == null ? "in your accounts"
                          : [part.name && part.name !== part.symbol ? part.name : null,
                            Number(part.weight) < 100 ? `${pctText(part.weight)} of it` : null].filter(Boolean).join(" · ")}
                      </span>
                    </Td>
                    <Td className={NUM}>{money(part.value)}</Td>
                    <Td className={NUM}>{shareText(part.share)}</Td>
                    {target && <Td className={WIDE_ONLY} />}
                    {target && <Td className={WIDE_ONLY} />}
                    <Td><From part={part} onClassify={(trigger) => onClassify(part, trigger)} /></Td>
                  </tr>
                ))}
              </Fragment>
            );
          })}
        </tbody>
        <tfoot>
          <tr className="font-semibold">
            <Td>Total</Td>
            <Td className={NUM}>{money(data.total)}</Td>
            <Td className={NUM}>100.0%</Td>
            {target && <Td className={cn(NUM, WIDE_ONLY)}>100.0%</Td>}
            {target && <Td className={WIDE_ONLY} />}
            <Td />
          </tr>
        </tfoot>
      </Table>
    </Card>
    </Pickable>
  );
}

/** What is unclassified: its value and share, Classify for the largest, the
 * rest in the table's Unclassified row, and a change request to the agent. */
function UnclassifiedCard({ data, currency, asked, onClassify, onMore }: {
  data: Allocation;
  currency: string;
  asked: Asked;
  onClassify: (symbol: string, name: string | null, trigger: HTMLElement) => void;
  onMore: () => void;
}) {
  const agent = useAgentUi();
  const { symbols, value, share } = data.unclassified;
  const more = symbols.length - CLASSIFY_BUTTONS;
  // A change request with each fund as its own item, largest first.
  const askAgent = (button: HTMLElement) => {
    const items = classifyItems(symbols.map((s) => s.symbol), asked.scope, asked.asOf, button);
    agent?.startConversation(items, "change", CLASSIFY_REQUEST, button);
  };
  return (
    <Pickable anchor={allocationAnchor("unclassified", asked.scope, asked.asOf)}
      label={`Unclassified · ${formatMoney(value, { currency })}`}>
    <Card role="region" aria-label="Unclassified" className="flex flex-wrap items-center gap-x-4 gap-y-2.5 border-dashed">
      <h2 className="flex-[1_1_16rem] text-sm font-semibold">
        {formatMoney(value, { currency })} ({shareText(share)}) is unclassified
      </h2>
      <div className="flex flex-wrap items-center gap-2">
        {symbols.slice(0, CLASSIFY_BUTTONS).map((s) => (
          <Button key={s.symbol} type="button" variant="outline" size="sm" className="max-w-[16rem]"
            onClick={(event) => onClassify(s.symbol, s.name, event.currentTarget)}>
            <span className="truncate">Classify {s.symbol}</span>
          </Button>
        ))}
        {more > 0 && (
          <Button type="button" variant="ghost" size="sm" onClick={onMore}>{more} more</Button>
        )}
        {agent?.canAsk && agent.summary && (
          <Button type="button" variant="outline" size="sm" className="border-agent-border text-agent"
            onClick={(event) => askAgent(event.currentTarget)}>
            Have {agent.summary.agent.name} classify them
          </Button>
        )}
      </div>
    </Card>
    </Pickable>
  );
}

/** "Where each class sits": each class's value by tax type or by account
 * group, with the part of the class held there. Both groupings come in the
 * one answer. */
function LocationGrid({ data, asked, currency, stale, by, onBy }: {
  data: Allocation;
  asked: Asked;
  currency: string;
  stale: boolean;
  by: LocationBy;
  onBy: (by: LocationBy) => void;
}) {
  const money = (v: string) => formatMoney(v, { currency });
  const totals = data.location.totals[by] ?? [];
  const head = (key: string) => (by === "tax_treatment" ? taxTreatmentLabel(key) : investmentGroupLabel(key));
  const classValue = new Map(data.classes.map((c) => [c.class, c.value]));
  const byLabel = LOCATION_OPTIONS.find((o) => o.value === by)?.label;
  return (
    <Pickable anchor={allocationAnchor("location", asked.scope, asked.asOf, { location_by: by })}
      label={`Where each class sits · ${byLabel}`}>
    <Card role="region" aria-label="Where each class sits" aria-busy={stale || undefined}
      className={cn("px-2 pt-4 transition-opacity sm:px-3", stale && "opacity-50")}>
      <div className="mx-2 mb-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold">Where each class sits</h2>
        <Segmented label="Columns" options={LOCATION_OPTIONS} value={by} onChange={onBy} />
      </div>
      <Table aria-label="Where each class sits">
        <thead>
          <tr>
            <Th scope="col">Asset class</Th>
            {totals.map((t) => <Th key={t.key} scope="col" className={NUM}>{head(t.key)}</Th>)}
            <Th scope="col" className={NUM}>Total</Th>
          </tr>
        </thead>
        <tbody>
          {data.location[by].map((row) => (
            <tr key={row.class}>
              <Td>
                <span className="flex items-center gap-2 font-medium"><Swatch assetClass={row.class} />{assetClassLabel(row.class)}</span>
              </Td>
              {totals.map((t) => {
                const cell = row.cells.find((c) => c.key === t.key);
                const none = !cell || Number(cell.value) === 0;
                return (
                  <Td key={t.key} className={NUM}>
                    {none ? <span className="text-muted-foreground">—</span> : (
                      <>
                        {money(cell.value)}
                        {cell.share_of_class != null && (
                          <span className="ml-1.5 text-xs text-muted-foreground">{shareText(cell.share_of_class)}</span>
                        )}
                      </>
                    )}
                  </Td>
                );
              })}
              <Td className={cn(NUM, "font-semibold")}>{money(classValue.get(row.class) ?? "0")}</Td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr className="font-semibold">
            <Td>Total</Td>
            {totals.map((t) => <Td key={t.key} className={NUM}>{money(t.value)}</Td>)}
            <Td className={NUM}>{money(data.total)}</Td>
          </tr>
        </tfoot>
      </Table>
    </Card>
    </Pickable>
  );
}

/** "Mix over time": the mix on the chart's days over the period, from its
 * own read (decision 332), so the cards above never wait for it. The
 * table's day comes from GET /investments/allocation and the chart's days
 * from the history; on the same day a class can differ between the two by
 * up to a cent, which is accepted, not reconciled. */
function MixOverTime({ scope, view, currency }: { scope: AllocationScope; view: PerformanceView; currency: string }) {
  const history = useQuery(allocationHistoryQuery(scope, view));
  const period = history.data?.period;
  return (
    <Pickable anchor={period && assetMixChartAnchor(scope, period)} label="Chart · Mix over time">
    <Card role="region" aria-label="Mix over time" className="space-y-2">
      <h2 className="text-base font-semibold">Mix over time</h2>
      <QueryState query={history} what="the mix over time">
        {(data) => (
          <AssetMixChart data={data} currency={currency} stale={history.isPlaceholderData}
            label="Share of each asset class over the period" />
        )}
      </QueryState>
    </Card>
    </Pickable>
  );
}

/** The Allocation tab (#1345, decision 349), on the Investments page and an
 * account page: the scope's asset mix on the "as of" day (the view's end,
 * shared with Holdings and Performance), what is unclassified, and where
 * each class sits (not on an account page: one account fills one column).
 * Below them, the mix over time over the period chosen by the chips. Every
 * figure comes from GET /investments/allocation and its history; the page
 * only formats. */
export function AllocationTab({ scope, view, onChange, location = "tax_treatment", onLocation, currency = "USD", accountName, closed = false }: {
  scope: AllocationScope;
  view: PerformanceView;
  onChange: (change: Partial<PerformanceView>) => void;
  location?: LocationBy;
  onLocation?: (by: LocationBy) => void;
  currency?: string;
  /** An account page's account name, for the target dialog's title. */
  accountName?: string;
  /** A closed account: its target is shown, never changed. */
  closed?: boolean;
}) {
  const today = useLedgerToday();
  const query = useQuery(allocationQuery(scope, view.end || undefined));
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const [classifying, setClassifying] = useState<Classifying | null>(null);
  const [targeting, setTargeting] = useState<HTMLElement | null>(null);
  // A target is a scope's today (decision 373): none for a tax type, none on
  // a past day, and a closed account's is read-only.
  const canTarget = !scope.tax_treatment && !closed && (!view.end || view.end === today);
  const scopeName = scope.account ? (accountName ?? "this account")
    : scope.group ? investmentGroupLabel(scope.group) : "All accounts";
  const stale = query.isPlaceholderData;
  const asked: Asked = { scope, asOf: view.end || undefined };
  const showUnclassified = () => {
    setOpen((current) => ({ ...current, unclassified: true }));
    requestAnimationFrame(() => document.getElementById("allocation-unclassified")?.scrollIntoView?.({ block: "center" }));
  };
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <Segmented<Period | "">
          label="Period"
          options={PERIOD_OPTIONS}
          value={view.start ? "" : view.period}
          onChange={(period) => period && onChange({ period, start: "" })}
        />
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          <Label htmlFor="allocation-as-of" className="text-xs font-normal text-muted-foreground">As of</Label>
          <DateInput id="allocation-as-of" value={view.end || query.data?.as_of || today} max={today}
            onCommit={(end) => onChange({ end: end === today ? "" : end })}
            className="h-8 w-auto bg-background text-foreground" />
        </span>
      </div>
      <QueryState query={query} what="the asset mix" isEmpty={(data) => data.classes.length === 0}
        empty="Nothing is held on this day.">
        {(data) => (
          <>
            <MixCard data={data} asked={asked} currency={currency} stale={stale} open={open}
              onToggle={(c) => setOpen((current) => ({ ...current, [c]: !current[c] }))}
              onClassify={(part, trigger) => part.symbol && setClassifying({ symbol: part.symbol, name: part.name, trigger })}
              onTarget={canTarget ? setTargeting : undefined} />
            {data.unclassified.symbols.length > 0 && (
              <UnclassifiedCard data={data} currency={currency} asked={asked} onMore={showUnclassified}
                onClassify={(symbol, name, trigger) => setClassifying({ symbol, name, trigger })} />
            )}
            {!scope.account && (
              <LocationGrid data={data} asked={asked} currency={currency} stale={stale} by={location}
                onBy={(by) => onLocation?.(by)} />
            )}
            <MixOverTime scope={scope} view={view} currency={currency} />
            {classifying && (
              <ClassifyDialog symbol={classifying.symbol} name={classifying.name}
                stored={storedMix(data, classifying.symbol)} trigger={classifying.trigger}
                onClose={() => setClassifying(null)} />
            )}
            {targeting && (
              <TargetDialog scope={{ group: scope.group, account: scope.account }} scopeName={scopeName}
                stored={data.target?.mix ?? null} trigger={targeting} onClose={() => setTargeting(null)} />
            )}
          </>
        )}
      </QueryState>
    </div>
  );
}
