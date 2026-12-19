import { Fragment, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { Link } from "react-router-dom";
import { lotAnchor } from "../../agent-ui/holdingAnchors";
import { Pickable } from "../../agent-ui/Pickable";
import { taxAnchor, unsoldHoldingAnchor } from "../../agent-ui/taxAnchors";
import type { components } from "../../api/schema";
import { holdingLinkStyle, holdingPath } from "../../components/HoldingLinks";
import { LotImportDialog } from "../../components/LotImportDialog";
import { Segmented } from "../../components/Segmented";
import { Button, Card, ErrorText, Table, Td, Th } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneySign } from "../../lib/money";
import { toneClass } from "../../lib/performance";
import { taxUnsoldQuery, type TaxHolding, type TaxLot, type TaxScope, type TaxUnsold, type UnsoldView } from "../../lib/tax";
import { cn } from "../../lib/utils";
import { fmtQuantity } from "../Positions";

type LotPage = components["schemas"]["LotPageOut"];
type Money = (value: string | null | undefined, signed?: boolean) => string;

const NUM = "text-right tabular-nums";
const VIEWS: { value: UnsoldView; label: string }[] = [
  { value: "holding", label: "By holding" },
  { value: "lot", label: "By lot" },
  { value: "losses", label: "Losses only" },
];

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
const Dash = () => <span className="text-muted-foreground">—</span>;

function Gain({ value, money }: { value: string | null | undefined; money: Money }) {
  if (value == null) return <Dash />;
  return <span className={toneClass(value)}>{money(value, true)}</span>;
}

/** A holding's lots under its row (GET /positions/{id}/lots), then its
 * shares outside every lot, whose gain is never guessed. */
function HoldingLots({ holding, money, account }: { holding: TaxHolding; money: Money; account: boolean }) {
  const span = account ? 7 : 6;
  const lots = useQuery({
    queryKey: ["position-lots", holding.position_id, "tax", 200],
    queryFn: async (): Promise<LotPage> => {
      const { data, error } = await api.GET("/positions/{position_id}/lots", {
        params: { path: { position_id: holding.position_id! }, query: { limit: 200 } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  if (!lots.data) {
    return (
      <tr><Td colSpan={span} className="pl-10 text-xs text-muted-foreground">
        {lots.error ? `Could not load the lots: ${lots.error.message}` : "Loading lots…"}
      </Td></tr>
    );
  }
  const { lots: rows, summary, unallocated_value: unallocatedValue, next_cursor: more } = lots.data;
  return (
    <>
      {rows.map((lot) => {
        const long = lot.term === "long";
        return (
          <tr key={lot.id} className="text-[13px] hover:bg-muted/50">
            <Th scope="row" className="pl-10 text-left font-normal text-foreground">
              {formatDate(lot.acquired_on)}
              <span className="ml-1 text-xs text-muted-foreground">{fmtQuantity(lot.remaining)} sh</span>
            </Th>
            {account && <Td />}
            <Td className={NUM}>{money(lot.remaining_basis)}</Td>
            <Td className={NUM}>{money(lot.market_value)}</Td>
            <Td className={NUM}>{long ? <Dash /> : <Gain value={lot.unrealized_gain} money={money} />}</Td>
            <Td className={NUM}>{long ? <Gain value={lot.unrealized_gain} money={money} /> : <Dash />}</Td>
            <Td className="text-muted-foreground">
              {long ? "Long" : lot.long_on ? `long-term from ${formatDate(lot.long_on)}` : "Short"}
            </Td>
          </tr>
        );
      })}
      {moneySign(summary.unallocated_quantity) > 0 && (
        <tr className="text-[13px]">
          <Td className="pl-10">
            Not in a lot
            <span className="ml-1 text-xs text-muted-foreground">{fmtQuantity(summary.unallocated_quantity)} sh</span>
          </Td>
          {account && <Td />}
          <Td className={NUM}><span className="text-muted-foreground">unknown</span></Td>
          <Td className={NUM}>{money(unallocatedValue)}</Td>
          <Td className={NUM}><Dash /></Td>
          <Td className={NUM}><Dash /></Td>
          <Td />
        </tr>
      )}
      {more != null && (
        <tr><Td colSpan={span} className="pl-10 text-xs">
          <Link className={holdingLinkStyle} to={holdingPath(holding.account_id, holding.symbol)}>
            Every lot of {holding.symbol}
          </Link>
        </Td></tr>
      )}
    </>
  );
}

/** One holding: its lots' basis, value and gain by term (null terms and
 * cost for a holding with no lots), what its figures leave out, and its
 * lots under it. */
function HoldingRow({ holding, year, money, account, onImport }: {
  holding: TaxHolding;
  year?: number;
  money: Money;
  account: boolean;
  onImport: (holding: TaxHolding, trigger: HTMLElement) => void;
}) {
  const [open, setOpen] = useState(false);
  const notes = [
    moneySign(holding.not_in_lot) > 0 && holding.lot_count > 0 ? `${fmtQuantity(holding.not_in_lot)} shares not in a lot` : "",
    holding.lots_without_gain > 0 ? `${plural(holding.lots_without_gain, "lot", "lots")} without a gain; value and cost count the lots with a gain` : "",
  ].filter(Boolean);
  const noLots = holding.lot_count === 0 && moneySign(holding.over_count) === 0;
  return (
    <>
      {/* The row is the Tax view's lot-based figures for one account's
          holding (`unsold_holding`), never the Holdings tab's `holding`. */}
      <Pickable anchor={unsoldHoldingAnchor(holding.account_id, holding.symbol, year)}
        label={`${holding.symbol} in ${holding.account_name} · ${money(holding.lot_count > 0 ? holding.lots_value : holding.market_value)} · Not sold yet`}>
        <tr className="hover:bg-muted/50" data-incomplete={holding.lots_without_gain > 0 || undefined}>
          <Td>
            <div className="flex items-start">
              {holding.lot_count > 0 && holding.position_id ? (
                <button type="button" aria-expanded={open} aria-label={`${holding.symbol} lots`} onClick={() => setOpen(!open)}
                  className="mr-1 inline-flex size-6 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground">
                  <ChevronRight aria-hidden="true" className={cn("size-3.5 transition-transform", open && "rotate-90")} />
                </button>
              ) : <span className="mr-1 inline-block size-6" />}
              <div>
                <Link to={holdingPath(holding.account_id, holding.symbol)} className={holdingLinkStyle}>{holding.symbol}</Link>
                {holding.name && <span className="ml-1.5 text-xs text-muted-foreground">{holding.name}</span>}
                {notes.length > 0 && <div className="text-xs text-muted-foreground">{notes.join(" · ")}</div>}
              </div>
            </div>
          </Td>
          {account && <Td className="text-muted-foreground">{holding.account_name}</Td>}
          {/* A holding whose lots are not counted shows its whole value, no cost. */}
          <Td className={NUM}>{holding.lot_count > 0 ? money(holding.lots_cost_basis) : <Dash />}</Td>
          <Td className={NUM}>{money(holding.lot_count > 0 ? holding.lots_value : holding.market_value)}</Td>
          <Td className={NUM}><Gain value={holding.short_term_gain} money={money} /></Td>
          <Td className={NUM}><Gain value={holding.long_term_gain} money={money} /></Td>
          <Td>
            {noLots ? (
              <span className="flex flex-wrap items-center gap-x-2 text-muted-foreground">
                No lots
                <Button type="button" variant="ghost" size="sm" className="h-auto px-1 py-0 text-primary"
                  onClick={(event) => onImport(holding, event.currentTarget)}>
                  Import lots
                </Button>
              </span>
            ) : moneySign(holding.over_count) > 0 ? (
              <span className="text-muted-foreground">not counted</span>
            ) : (
              <span className="text-muted-foreground">{plural(holding.lot_count, "lot", "lots")}</span>
            )}
          </Td>
        </tr>
      </Pickable>
      {open && <HoldingLots holding={holding} money={money} account={account} />}
    </>
  );
}

function LotRow({ lot, money, account }: { lot: TaxLot; money: Money; account: boolean }) {
  const long = lot.term === "long";
  return (
    <Pickable anchor={lotAnchor(lot.account_id, lot.symbol, lot.lot_id)}
      label={`${lot.symbol} lot of ${formatDate(lot.acquired_on)} · ${money(lot.gain, true)}`}>
      <tr className="hover:bg-muted/50">
        <Td>
          <Link to={holdingPath(lot.account_id, lot.symbol)} className={holdingLinkStyle}>{lot.symbol}</Link>
          <div className="text-xs text-muted-foreground">
            {formatDate(lot.acquired_on)} · {fmtQuantity(lot.quantity)} sh
          </div>
        </Td>
        {account && <Td className="text-muted-foreground">{lot.account_name}</Td>}
        <Td className={NUM}>{money(lot.cost_basis)}</Td>
        <Td className={NUM}>{money(lot.value)}</Td>
        <Td className={NUM}>{long ? <Dash /> : <Gain value={lot.gain} money={money} />}</Td>
        <Td className={NUM}>{long ? <Gain value={lot.gain} money={money} /> : <Dash />}</Td>
        <Td className="text-muted-foreground">{long ? "Long" : `long-term from ${formatDate(lot.long_from)}`}</Td>
      </tr>
    </Pickable>
  );
}

/** What the lots' figures leave out, in one line (the read's `excluded`). */
function excludedLine(data: TaxUnsold): string {
  const name = (id: string) => data.accounts.find((a) => a.account_id === id)?.name ?? "";
  const ex = data.excluded;
  return [
    ...ex.not_in_lot.map((h) => `${fmtQuantity(h.quantity)} ${h.symbol} shares not in a lot (${name(h.account_id)})`),
    ...ex.over_count.map((h) => `${h.symbol}: lots hold more than ${name(h.account_id)} reports`),
    ex.no_cost_lots > 0 ? `${plural(ex.no_cost_lots, "lot", "lots")} with no cost` : "",
    ex.no_price_lots > 0 ? `${plural(ex.no_price_lots, "lot", "lots")} with no price` : "",
  ].filter(Boolean).join(" · ");
}

/** "Not sold yet" (#1346, decision 369): what a sale today would realize
 * across the taxable accounts in scope, by holding (each opening to its
 * lots), by lot, or losses only. Every figure and total is the server's
 * (GET /investments/tax/unsold); the card only draws. */
export function NotSoldCard({ scope, year, currency = "USD" }: { scope: TaxScope; year?: number; currency?: string }) {
  const [view, setView] = useState<UnsoldView>("holding");
  const query = useInfiniteQuery(taxUnsoldQuery(scope, view));
  const [importing, setImporting] = useState<{ holding: TaxHolding; trigger: HTMLElement } | null>(null);
  const money: Money = (value, signed = false) =>
    formatMoney(value, { currency, ...(signed ? { signDisplay: "always" as const } : {}) });
  const first = query.data?.pages[0];
  const holdings = query.data?.pages.flatMap((p) => p.holdings) ?? [];
  const lots = query.data?.pages.flatMap((p) => p.lots) ?? [];
  const empty = first && (view === "holding" ? holdings.length === 0 : lots.length === 0);
  const excluded = first ? excludedLine(first) : "";
  // One account's page needs no Account column.
  const account = !scope.account;
  return (
    <Card role="region" aria-label="Not sold yet" aria-busy={query.isFetching || undefined} className="space-y-3 px-2 py-3 sm:px-3">
      <div className="mx-1 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold">Not sold yet</h2>
        <Segmented<UnsoldView> label="Show" options={VIEWS} value={view} onChange={setView} />
      </div>
      {query.error && <ErrorText>{`Could not load what is not sold yet: ${query.error.message}`}</ErrorText>}
      {empty && (
        <p className="mx-1 text-sm text-muted-foreground">
          {view === "losses" ? "No lot is worth less than it cost." : "Nothing is held in a taxable account."}
        </p>
      )}
      {first && !empty && (
        <Table aria-label="Not sold yet">
          <thead>
            <tr>
              <Th scope="col">Holding</Th>
              {account && <Th scope="col">Account</Th>}
              <Th scope="col" className={NUM}>Cost basis</Th>
              <Th scope="col" className={NUM}>Value</Th>
              <Th scope="col" className={NUM}>Short-term</Th>
              <Th scope="col" className={NUM}>Long-term</Th>
              <Th scope="col">{view === "holding" ? "Lots" : "Term"}</Th>
            </tr>
          </thead>
          <tbody>
            {view === "holding"
              ? holdings.map((h) => (
                <Fragment key={`${h.account_id}:${h.symbol}`}>
                  <HoldingRow holding={h} year={year} money={money} account={account}
                    onImport={(holding, trigger) => setImporting({ holding, trigger })} />
                </Fragment>
              ))
              : lots.map((lot) => <LotRow key={lot.lot_id} lot={lot} money={money} account={account} />)}
          </tbody>
          <tfoot>
            <Pickable anchor={taxAnchor(scope, year, "unsold_table", view)}
              label={`Not sold yet · ${VIEWS.find((v) => v.value === view)?.label} · Total`}>
              <tr className="font-medium">
                <Th scope="row" colSpan={account ? 2 : 1} className="text-foreground">Total</Th>
                <Td className={NUM}>{money(first.totals.cost_basis)}</Td>
                <Td className={NUM}>{money(first.totals.value)}</Td>
                <Td className={NUM}><Gain value={first.totals.short_term_gain} money={money} /></Td>
                <Td className={NUM}><Gain value={first.totals.long_term_gain} money={money} /></Td>
                <Td />
              </tr>
            </Pickable>
          </tfoot>
        </Table>
      )}
      {query.hasNextPage && (
        <Button type="button" variant="ghost" size="sm" disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}>
          Show more
        </Button>
      )}
      {excluded && <p className="mx-1 text-xs text-muted-foreground">Not in the totals: {excluded}</p>}
      {importing && (
        <LotImportDialog accountId={importing.holding.account_id} symbol={importing.holding.symbol}
          trigger={importing.trigger} onClose={() => setImporting(null)} />
      )}
    </Card>
  );
}
