import { useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import type { components } from "../api/schema";
import { GainText, holdingLinkStyle, holdingPath, holdingsSummaryQuery, type Unvested } from "../components/HoldingLinks";
import { portfolioQuery } from "../components/HoldingsTable";
import { LotImportDialog } from "../components/LotImportDialog";
import { PageHeader } from "../components/PageHeader";
import { QueryState } from "../components/QueryState";
import { StatTile } from "../components/StatTile";
import { Badge, Button, Card, CardTitle, ErrorText, Table, Td, Th, buttonVariants } from "../components/ui";
import { api, errorDetail } from "../lib/api";
import { useSettledToday } from "../lib/clock";
import { formatDate } from "../lib/dates";
import { providerName } from "../lib/feedProviders";
import { formatCoinPrice, formatMoney, moneySign } from "../lib/money";
import { symbolKey } from "../lib/symbols";
import { cn } from "../lib/utils";
import { fmtQuantity } from "./Positions";
import { LotDrawer, LotTerm, lotSource } from "./holding/LotDrawer";
import { HoldingPerformance } from "./holding/HoldingPerformance";
import { Rate } from "../components/PerformanceFigures";
import { Explainer } from "../components/Tooltip";
import { benchmarkLabel, rateText } from "../lib/performance";
import { Vesting } from "./holding/Vesting";
import { VOID_CLOSED_CONFIRM, useVoidClosedLot } from "./holding/closedLots";
import { Pickable, usePickable } from "../agent-ui/Pickable";
import { lotFigureAnchor } from "../agent-ui/performanceAnchors";
import { holdingAnchor, lotAnchor } from "../agent-ui/holdingAnchors";
import { useLiveHighlight } from "../agent-ui/useLiveHighlight";
import { AgentLiveTag } from "../agent-ui/LiveRow";
import { useAgentUi } from "../agent-ui/AgentProvider";
import type { ReactNode } from "react";

type Account = components["schemas"]["AccountOut"];
type Position = components["schemas"]["PositionOut"];
type LotPage = components["schemas"]["LotPageOut"];
type SaleGain = components["schemas"]["SaleGainOut"];
type Disposition = components["schemas"]["DispositionOut"];

const holdingTile = "rounded-lg bg-muted/50 px-3 py-2";

const numeric = "text-right tabular-nums";
const muted = "text-xs text-muted-foreground";

export default function Holding() {
  const { accountId, symbol: routeSymbol } = useParams<{ accountId: string; symbol: string }>();
  const symbol = symbolKey(routeSymbol ?? "");
  const account = useQuery({
    queryKey: ["account", accountId],
    enabled: !!accountId,
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}", {
        params: { path: { account_id: accountId! } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  return (
    <QueryState query={account} what="account">
      {(data) => data.type !== "brokerage"
        ? <p className="text-sm text-muted-foreground">This account holds no investments.</p>
        : <AccountHolding key={`${data.id}/${symbol}`} account={data} symbol={symbol} />}
    </QueryState>
  );
}

function Breadcrumb({ account, symbol }: { account: Account; symbol: string }) {
  return (
    <nav className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground" aria-label="Breadcrumb">
      <Link className={holdingLinkStyle} to="/investments">Investments</Link><span aria-hidden="true">/</span>
      <Link className={holdingLinkStyle} to={`/accounts/${account.id}`}>{account.name}</Link><span aria-hidden="true">/</span>
      <span aria-current="page" className="text-foreground">{symbol}</span>
    </nav>
  );
}

/** The other open accounts holding the same security (#1343), each a link
 * to its holding there; nothing when there are none. */
function AlsoHeldIn({ accountId, symbol }: { accountId: string; symbol: string }) {
  const portfolio = useQuery(portfolioQuery({ group_by: "holding" }));
  const names = new Map(portfolio.data?.accounts.map((a) => [a.account_id, a.name]));
  const holders = portfolio.data?.sections.flatMap((section) => section.holdings)
    .filter((holding) => holding.symbol === symbol)
    .flatMap((holding) => holding.account_ids) ?? [];
  const others = [...new Set(holders)].filter((id) => id !== accountId && names.has(id));
  if (others.length === 0) return null;
  return (
    <p className="text-sm text-muted-foreground">
      Also held in{" "}
      {others.map((id, i) => (
        <span key={id}>
          {i > 0 && ", "}
          <Pickable anchor={holdingAnchor(symbol, { columns: null }, { account: id })} label={`Holding · ${symbol} in ${names.get(id)}`}>
            <Link className={holdingLinkStyle} to={holdingPath(id, symbol)}>{names.get(id)}</Link>
          </Pickable>
        </span>
      ))}
    </p>
  );
}

/** A holding of an account whose holdings come from the feed with no
 * position yet (#1343, #1324): its figures from the newest set, and an
 * empty Lots card. */
function FeedHolding({ account, symbol }: { account: Account; symbol: string }) {
  const portfolio = useQuery(portfolioQuery({ account: account.id }));
  const [benchmarks, setBenchmarks] = useState<string[] | null>(null);
  return (
    <QueryState query={portfolio} what="holding">
      {(data) => {
        const line = data.accounts[0]?.lines.find((row) => row.symbol === symbol);
        const currency = account.currency;
        const money = (value: string | null | undefined) => formatMoney(value, { currency });
        if (!line) return <p className="text-sm text-muted-foreground">No holding for {symbol} in this account.</p>;
        const quote = line.kind === "crypto" ? formatCoinPrice(line.price, { currency }) : money(line.price);
        const asOf = line.price_as_of ?? data.accounts[0]?.as_of;
        return (
          <div className="mx-auto max-w-6xl space-y-5">
            <Breadcrumb account={account} symbol={symbol} />
            <PageHeader
              title={<><span className="font-mono">{symbol}</span>{line.name && <> <span className="text-lg font-medium text-muted-foreground">{line.name}</span></>}</>}
              subtitle={<>{account.name}{account.feed_provider && ` · from ${providerName(account.feed_provider)}`}{line.price != null && asOf && ` · ${quote} as of ${formatDate(asOf)}`}</>}
            />
            <AlsoHeldIn accountId={account.id} symbol={symbol} />
            <HoldingHeader account={account} symbol={symbol}>
              <StatTile className={holdingTile} label="Shares" value={fmtQuantity(line.quantity)} />
              <StatTile className={holdingTile} label="Value" value={money(line.market_value)} />
              <StatTile className={holdingTile} label="Cost basis" value={money(line.cost_basis)} />
              <StatTile className={holdingTile} label="Unrealized gain" value={
                <GainText amount={line.unrealized_gain} pct={line.gain_pct} currency={currency} showPercentOnPhone />
              } />
            </HoldingHeader>
            <HoldingPerformance accountId={account.id} symbol={symbol} currency={currency} feed
              benchmarks={benchmarks} onBenchmarks={setBenchmarks} />
            <NoLots account={account} symbol={symbol} />
          </div>
        );
      }}
    </QueryState>
  );
}

/** A feed holding's Lots card before any lot is captured: one line, the
 * broker's lot file to import, and a change request to the agent naming the
 * capture. */
function NoLots({ account, symbol }: { account: Account; symbol: string }) {
  const agent = useAgentUi();
  const [importing, setImporting] = useState<HTMLElement | null>(null);
  return (
    <Card role="region" aria-label="Lots" className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <CardTitle className="mb-0">Lots</CardTitle>
        <p className={muted}>No lots yet.</p>
      </div>
      <span className="flex flex-wrap gap-2">
        {!account.closed_at && (
          <Button type="button" variant="outline" size="sm" onClick={(event) => setImporting(event.currentTarget)}>
            Import lots
          </Button>
        )}
        {importing && (
          <LotImportDialog accountId={account.id} symbol={symbol} trigger={importing} onClose={() => setImporting(null)} />
        )}
        {agent?.canAsk && agent.summary && (
          <Button type="button" variant="outline" size="sm" className="border-agent-border text-agent"
            onClick={(event) => agent.startConversation([{
              anchor: holdingAnchor(symbol, { columns: null }, { account: account.id }),
              label: `Holding · ${symbol} in ${account.name}`,
              element: event.currentTarget,
            }], "change", CAPTURE_REQUEST, event.currentTarget)}>
            Ask {agent.summary.agent.name}
          </Button>
        )}
      </span>
    </Card>
  );
}

/** The change request a feed holding with no lots opens. */
export const CAPTURE_REQUEST = "Capture this holding's lots from my broker's lot list (upsert_lots).";

/** A holding found by its position, whatever the newest set holds (#1324):
 * a symbol the feed no longer reports keeps its lots and closed lots. With
 * no position, an award, else a feed line, else nothing. */
function AccountHolding({ account, symbol }: { account: Account; symbol: string }) {
  const summary = useQuery(holdingsSummaryQuery(account.id));
  const positions = useQuery({
    queryKey: ["positions", account.id, "holding", symbol],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/positions", {
        params: { path: { account_id: account.id }, query: { include_closed: true, symbol } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  return (
    <QueryState query={summary} what="holding summary">
      {(data) => (
        <QueryState query={positions} what="position">
          {(rows) => {
            const position = rows.find((row) => row.closed_at == null) ?? rows.at(-1);
            const award = data.unvested?.find((item) => item.symbol === symbol);
            if (position || award) {
              return <HoldingDetail account={account} symbol={symbol} position={position} award={award} />;
            }
            return account.holdings_source === "feed" ? <FeedHolding account={account} symbol={symbol} />
              : <p className="text-sm text-muted-foreground">No holding for {symbol} in this account.</p>;
          }}
        </QueryState>
      )}
    </QueryState>
  );
}

type SelectedLot = { id: string; trigger: HTMLButtonElement };

/** The holding's totals, its header: the holding to ask about (#1341 2c),
 * lit when a live change names its position. */
function HoldingHeader({ account, symbol, positionId, open = true, figures = {}, children }: {
  account: Account;
  symbol: string;
  positionId?: string;
  /** An open holding: a sold-out one or an award with nothing owned has
   * no line in the holdings to ask about. */
  open?: boolean;
  figures?: Record<string, string | null | undefined>;
  children: ReactNode;
}) {
  const { props, element } = usePickable<HTMLElement>(
    open ? holdingAnchor(symbol, { columns: null }, { account: account.id }) : undefined, `Holding · ${symbol} in ${account.name}`);
  const highlight = useLiveHighlight("position", positionId, figures, element);
  return (
    <section aria-label={`${symbol} totals`} className="grid grid-cols-2 gap-3 sm:grid-cols-4" {...props} {...highlight?.props}>
      {children}
      {highlight?.agent && <AgentLiveTag />}
    </section>
  );
}

/** A lot's row: the lot to ask about, lit when a live change names it. */
function LotRow({ lot, accountId, symbol, benchmark, children }: {
  lot: LotPage["lots"][number];
  accountId: string;
  symbol: string;
  /** The benchmark the card compares with, as the lots read takes it. */
  benchmark?: string;
  children: ReactNode;
}) {
  const { props, element } = usePickable<HTMLTableRowElement>(
    lotAnchor(accountId, symbol, lot.id, benchmark), `Lot · ${symbol} · ${formatDate(lot.acquired_on)}`);
  const highlight = useLiveHighlight("lot", lot.id,
    { remaining: lot.remaining, basis: lot.remaining_basis, value: lot.market_value, plan: lot.plan }, element);
  return <tr className="align-top hover:bg-muted/50" {...props} {...highlight?.props}>{children}</tr>;
}

function HoldingDetail({ account, symbol, position, award }: {
  account: Account;
  symbol: string;
  position?: Position;
  award?: Unvested;
}) {
  const [showClosed, setShowClosed] = useState(false);
  const [cursors, setCursors] = useState<string[]>([]);
  const [selected, setSelected] = useState<SelectedLot | null>(null);
  // The benchmarks the Performance card compares with; the lots' Benchmark
  // column follows the first (null: the server's default).
  const [benchmarks, setBenchmarks] = useState<string[] | null>(null);
  const lotBenchmark = benchmarks == null ? {} : { benchmark: benchmarks[0] ?? "none" };
  const currency = account.currency;
  const cursor = cursors.at(-1);
  const positionId = position?.id;
  const lots = useQuery({
    queryKey: ["position-lots", positionId, showClosed, cursor, lotBenchmark],
    enabled: positionId != null,
    placeholderData: keepPreviousData,
    queryFn: async () => {
      const { data, error } = await api.GET("/positions/{position_id}/lots", {
        params: {
          path: { position_id: positionId! },
          query: { cursor, show_closed: showClosed, returns: true, ...lotBenchmark },
        },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const lotPage = lots.data;
  const holding = lotPage?.position;
  const price = holding?.price ?? (position == null ? award?.price : null);
  const priceDate = holding?.price_as_of ?? (position == null ? award?.price_as_of : null);
  const quote = holding?.kind === "crypto" ? formatCoinPrice(price, { currency }) : formatMoney(price, { currency });
  const openLot = (id: string, trigger: HTMLButtonElement) => setSelected({ id, trigger });
  // An account whose holdings come from the feed (#1324): the feed is the
  // count, and the cost is the lots' only when they hold every share.
  const feed = account.holdings_source === "feed";
  const provider = account.feed_provider ? providerName(account.feed_provider) : "the feed";
  const costFrom = !feed || moneySign(holding?.quantity) <= 0 ? undefined
    : holding?.cost_source === "lots" ? "from your lots"
      : holding?.cost_source === "feed" ? `from ${provider}` : undefined;
  // A holding with shares today: a sold-out one has no line to ask about.
  const held = position != null && position.closed_at == null && moneySign(holding?.quantity ?? position.quantity) > 0;

  return (
    <div className="mx-auto max-w-6xl space-y-5">
      <Breadcrumb account={account} symbol={symbol} />
      <PageHeader
        title={<><span className="font-mono">{symbol}</span>{position?.name && <> <span className="text-lg font-medium text-muted-foreground">{position.name}</span></>}</>}
        subtitle={<>{account.name}{feed ? account.feed_provider && ` · from ${provider}` : " · entered in Purser"}{price && priceDate && ` · ${quote} as of ${formatDate(priceDate)}`}</>}
        actions={feed ? undefined
          : <Link className={buttonVariants({ variant: "outline" })} to={`/accounts/${account.id}?tab=positions`}>Edit positions</Link>}
      />
      <AlsoHeldIn accountId={account.id} symbol={symbol} />
      {(holding || !position) && (
        <HoldingHeader account={account} symbol={symbol} positionId={position?.id}
          open={held}
          figures={{ quantity: holding?.quantity, value: holding?.market_value, basis: holding?.cost_basis }}>
          <StatTile className={holdingTile} label="Shares" value={fmtQuantity(holding?.quantity ?? "0")} />
          <StatTile className={holdingTile} label="Value" value={formatMoney(holding ? holding.market_value : "0", { currency })} />
          <StatTile className={holdingTile} label="Cost basis" value={formatMoney(holding ? holding.cost_basis : "0", { currency })}
            hint={costFrom} />
          <StatTile className={holdingTile} label="Unrealized gain" value={
            <GainText amount={holding?.unrealized_gain ?? null} pct={holding?.gain_pct ?? null} currency={currency} showPercentOnPhone />
          } />
        </HoldingHeader>
      )}

      {position && (
        <HoldingPerformance accountId={account.id} symbol={symbol} currency={currency} feed={feed}
          benchmarks={benchmarks} onBenchmarks={setBenchmarks} />
      )}
      <Card role="region" aria-label="Lots">
        <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
          <div>
            <CardTitle className="mb-0">Lots</CardTitle>
            {(lotPage || !position) && (
              <p className={muted}>
                {lotPage?.summary.open_lots ?? 0} open {lotPage?.summary.open_lots === 1 ? "lot" : "lots"}, oldest first
                {lotPage?.summary.capture && ` · broker's lot list captured ${formatDate(lotPage.summary.capture.as_of)} (${lotPage.summary.capture.completeness})`}
              </p>
            )}
          </div>
          {position && (
            <label className="inline-flex min-h-9 cursor-pointer items-center gap-2 text-sm">
              <input className="size-4 accent-primary" type="checkbox" checked={showClosed}
                onChange={(event) => { setCursors([]); setShowClosed(event.target.checked); }} />
              Show closed lots
            </label>
          )}
        </div>
        <QueryState query={lots} what="lots">
          {(data) => (
            <>
              {/* Another page or benchmark loading: the last one, dimmed. */}
              <div aria-busy={lots.isPlaceholderData || undefined}
                className={cn("transition-opacity", lots.isPlaceholderData && "opacity-50")}>
                <LotsTable page={data} accountId={account.id} currency={currency} openLot={openLot} benchmark={benchmarks == null ? undefined : benchmarks[0] ?? "none"} />
              </div>
              {moneySign(data.summary.over_count) > 0 && (
                <Pickable anchor={lotAnchor(account.id, symbol)} questions="lot.over_count"
                  label={`${symbol} · ${fmtQuantity(data.summary.over_count)} shares beyond the count`}>
                  <p className="mt-3 text-sm">
                    Lots hold {fmtQuantity(data.summary.over_count)} more shares than {provider} reports: a sale not yet captured.
                  </p>
                </Pickable>
              )}
              {showClosed && !!data.closed?.length && (
                <ClosedLots rows={data.closed} currency={currency} readOnly={account.closed_at != null} />
              )}
              {(cursors.length > 0 || data.next_cursor != null) && (
                <div className="mt-3 flex justify-end gap-2">
                  <Button variant="outline" size="sm" disabled={!cursors.length}
                    onClick={() => setCursors((current) => current.slice(0, -1))}>Previous lots</Button>
                  <Button variant="outline" size="sm" disabled={data.next_cursor == null}
                    onClick={() => data.next_cursor != null && setCursors((current) => [...current, data.next_cursor!])}>Next lots</Button>
                </div>
              )}
            </>
          )}
        </QueryState>
        {position && <Realized accountId={account.id} symbol={symbol} currency={currency} />}
      </Card>
      {award && <Vesting accountId={account.id} symbol={symbol} currency={currency} openLot={openLot} />}
      {selected && <LotDrawer selection={selected} accountId={account.id} accountName={account.name}
        readOnly={account.closed_at != null}
        ask={lotAnchor(account.id, symbol, selected.id, lotBenchmark.benchmark)}
        symbol={symbol} currency={currency} onClose={() => setSelected(null)} />}
    </div>
  );
}

/** The lots; each lot's two return cells are figures to ask about
 * (decision 331). `benchmark` is the one the read asked for. */
function LotsTable({ page, accountId, currency, openLot, benchmark }: {
  page: LotPage;
  accountId: string;
  currency: string;
  openLot: (id: string, trigger: HTMLButtonElement) => void;
  benchmark?: string;
}) {
  const money = (value: string | null) => formatMoney(value, { currency });
  const { position, summary, lots, unallocated_value } = page;
  // The Total row adds up the rows above it: the holding's figures, which
  // the shares not in a lot complete; beyond the feed's count, the lots'
  // own (#1324), the holding's staying in the tiles.
  const total = moneySign(summary.over_count) > 0 ? page.lots_total : position;
  return (
    <Table aria-label="Lots" scrollLabel="Scroll lots" className="whitespace-nowrap [&_td]:px-2 [&_th]:px-2">
      <thead>
        <tr>
          <Th scope="col">Acquired</Th>
          <Th scope="col" className={numeric}>Shares</Th><Th scope="col" className={numeric}>Cost / share</Th>
          <Th scope="col" className={numeric}>Cost basis</Th><Th scope="col" className={numeric}>Value</Th>
          <Th scope="col" className={numeric}>Unrealized gain</Th>
          <Th scope="col" className={numeric}>
            <Explainer focusable name="Total return" body="Your cost grown with price and dividends since you bought, a yearly rate once a lot is a year old.">
              <span>Total return</span>
            </Explainer>
          </Th>
          <Th scope="col" className={numeric}>{page.benchmark ? benchmarkLabel(page.benchmark) : "Benchmark"}</Th>
          <Th scope="col">Term</Th>
        </tr>
      </thead>
      <tbody>
        {lots.map((lot) => (
          <LotRow key={lot.id} lot={lot} accountId={accountId} symbol={position.symbol} benchmark={benchmark}>
            <Th scope="row" className="text-foreground">
              <button type="button" className={holdingLinkStyle} onClick={(event) => openLot(lot.id, event.currentTarget)}>
                {formatDate(lot.acquired_on)}
              </button>
              {(lot.acquisition !== "unknown" || lot.plan) && (
                <div className={cn(muted, "font-normal")}>
                  {[lot.acquisition !== "unknown" && lotSource(lot.acquisition), lot.plan].filter(Boolean).join(" · ")}
                </div>
              )}
            </Th>
            <Td className={numeric}>
              {fmtQuantity(lot.remaining)}
              {lot.opened_quantity != null && fmtQuantity(lot.opened_quantity) !== fmtQuantity(lot.remaining) && (
                <div className={cn(muted, "max-sm:whitespace-normal")}>of {fmtQuantity(lot.opened_quantity)} acquired</div>
              )}
            </Td>
            <Td className={numeric}>{position.kind === "crypto" ? formatCoinPrice(lot.current_basis_per_share, { currency }) : money(lot.current_basis_per_share)}</Td>
            <Td className={numeric}>{money(lot.remaining_basis)}</Td>
            <Td className={numeric}>{money(lot.market_value)}</Td>
            <Td className={numeric}><GainText amount={lot.unrealized_gain} pct={null} currency={currency} /></Td>
            <Pickable anchor={lotFigureAnchor("lot_return", { id: lot.id, account: accountId, symbol: position.symbol }, benchmark)}
              label={`Lot of ${formatDate(lot.acquired_on)} · total return ${rateText(lot.total_return, "short")}`}>
              <Td className={numeric}><Rate rate={lot.total_return} short /></Td>
            </Pickable>
            <Pickable anchor={lotFigureAnchor("benchmark_return", { id: lot.id, account: accountId, symbol: position.symbol }, benchmark)}
              label={`Lot of ${formatDate(lot.acquired_on)} · ${page.benchmark ?? "benchmark"} ${rateText(lot.benchmark_return, "short")}`}>
              <Td className={cn(numeric, "text-muted-foreground")}>
                {lot.benchmark_return?.value == null ? <Rate rate={lot.benchmark_return} short /> : rateText(lot.benchmark_return, "short")}
              </Td>
            </Pickable>
            <Td><LotTerm term={lot.term} longOn={lot.long_on} /></Td>
          </LotRow>
        ))}
        {moneySign(summary.unallocated_quantity) > 0 && (
          <Pickable anchor={lotAnchor(accountId, position.symbol)} label={`${position.symbol} not in a lot`}>
          <tr className="text-muted-foreground">
            <Th scope="row">Not in a lot</Th>
            <Td className={numeric}>{fmtQuantity(summary.unallocated_quantity)}</Td>
            <Td className={numeric}>—</Td><Td className={numeric}>—</Td>
            <Td className={numeric}>{money(unallocated_value)}</Td>
            <Td className={numeric}>—</Td><Td className={numeric}>—</Td><Td className={numeric}>—</Td><Td />
          </tr>
          </Pickable>
        )}
      </tbody>
      <tfoot className="font-semibold">
        <tr>
          <Th scope="row" className="text-foreground">Total</Th>
          <Td className={numeric}>{fmtQuantity(total.quantity)}</Td><Td />
          <Td className={numeric}>{money(total.cost_basis)}</Td><Td className={numeric}>{money(total.market_value)}</Td>
          <Td className={numeric}><GainText amount={total.unrealized_gain} pct={null} currency={currency} /></Td>
          <Td /><Td /><Td />
        </tr>
      </tfoot>
    </Table>
  );
}

function Realized({ accountId, symbol, currency }: { accountId: string; symbol: string; currency: string }) {
  const today = useSettledToday();
  const year = today ? Number(today.slice(0, 4)) : null;
  const gains = useQuery({
    queryKey: ["realized-gains", accountId, symbol, year],
    enabled: year != null,
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/realized-gains", {
        params: { path: { account_id: accountId }, query: { year: year!, symbol } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const amount = (term: SaleGain) => (
    <><GainText amount={term.gain} pct={null} currency={currency} />{term.gain != null && term.incomplete && " (partial)"}</>
  );
  return (
    <QueryState query={gains} what="realized gains">
      {(data) => data.sales > 0 && (
        <p className="mt-3 flex flex-wrap gap-x-3 gap-y-1 text-sm">
          <strong className="font-semibold">Realized in {data.year}</strong>
          <span>Long-term {amount(data.long_sales)}</span>
          <span>Short-term {amount(data.short_sales)}</span>
          <span className="text-muted-foreground">
            From {data.sales} {data.sales === 1 ? "sale" : "sales"}
            {data.sales === 1 && data.last_sale_on && ` (${formatDate(data.last_sale_on)})`}
          </span>
        </p>
      )}
    </QueryState>
  );
}

/** The broker's closed lots with no lot of Purser's (#1324): sold before
 * Purser held them as lots. A voided one stays, read-only; nothing is
 * voided on a closed account. Not a pick until the sale kind comes with the
 * Tax tab (#1346). */
function ClosedLots({ rows, currency, readOnly }: {
  rows: Disposition[];
  currency: string;
  readOnly: boolean;
}) {
  const voidRow = useVoidClosedLot();
  const money = (value: string | null | undefined) => formatMoney(value, { currency });
  return (
    <div className="mt-4 space-y-2">
      <h3 className="text-sm font-semibold">Closed lots from your broker</h3>
      <Table aria-label="Closed lots" scrollLabel="Scroll closed lots" className="whitespace-nowrap [&_td]:px-2 [&_th]:px-2">
        <thead>
          <tr>
            <Th scope="col">Acquired</Th><Th scope="col">Sold</Th><Th scope="col" className={numeric}>Shares</Th>
            <Th scope="col" className={numeric}>Cost basis</Th><Th scope="col" className={numeric}>Proceeds</Th>
            <Th scope="col" className={numeric}>Realized gain</Th><Th scope="col">Term</Th>
            <Th scope="col" className={numeric}>Wash sale</Th><Th scope="col"><span className="sr-only">Void</span></Th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
              <tr key={row.id} className={cn("align-top", row.voided && "text-muted-foreground")}>
                <Th scope="row" className={cn(!row.voided && "text-foreground")}>{formatDate(row.acquired_on ?? row.disposed_on)}</Th>
                <Td>{formatDate(row.disposed_on)}</Td>
                <Td className={numeric}>{fmtQuantity(row.quantity)}</Td>
                <Td className={numeric}>{money(row.cost_basis)}</Td>
                <Td className={numeric}>{row.proceeds == null ? "no sale" : money(row.proceeds)}</Td>
                <Td className={numeric}><GainText amount={row.realized_gain} pct={null} currency={currency} /></Td>
                <Td>{row.term ? <Badge>{row.term === "long" ? "Long" : "Short"}</Badge> : "—"}</Td>
                <Td className={numeric}>{row.wash_sale_adjustment == null ? "—" : money(row.wash_sale_adjustment)}</Td>
                <Td>
                  {row.voided ? <Badge>Voided</Badge> : !readOnly && (
                    <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs"
                      disabled={voidRow.isPending}
                      onClick={() => { if (window.confirm(VOID_CLOSED_CONFIRM)) voidRow.mutate(row.id); }}>
                      Void
                    </Button>
                  )}
                </Td>
              </tr>
          ))}
        </tbody>
      </Table>
      {voidRow.error && <ErrorText>{voidRow.error.message}</ErrorText>}
    </div>
  );
}
