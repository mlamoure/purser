import { useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { lotAnchor } from "../../agent-ui/holdingAnchors";
import { Pickable } from "../../agent-ui/Pickable";
import { saleAnchor, taxAnchor } from "../../agent-ui/taxAnchors";
import { holdingLinkStyle, holdingPath } from "../../components/HoldingLinks";
import { LotImportDialog } from "../../components/LotImportDialog";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { StatTile } from "../../components/StatTile";
import { Button, Card, ErrorText, Table, Td, Th } from "../../components/ui";
import { errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { taxTreatmentLabel } from "../../lib/labels";
import { formatMoney, moneySign } from "../../lib/money";
import { toneClass, toneOf } from "../../lib/performance";
import {
  downloadSalesCsv,
  taxSalesQuery,
  taxSummaryQuery,
  type TaxSale,
  type TaxScope,
  type TaxSummary,
  type TaxTermTotal,
} from "../../lib/tax";
import { cn } from "../../lib/utils";
import { fmtQuantity } from "../Positions";
import { NotSoldCard } from "./NotSold";
import { SellEstimateDialog } from "./SellEstimate";

/** A tile on the muted panel, as the Holdings tab's (#829). */
const TILE = "rounded-lg bg-muted/50 px-3 py-2";
const NUM = "text-right tabular-nums";
/** How many lots "Turning long-term soon" lists before "Show all". */
const SOON_SHOWN = 8;

const TERM_LABEL = { short: "Short", long: "Long" } as const;
const TOTAL_LABEL = { short: "Short-term", long: "Long-term", unknown: "No term" } as const;

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** Whole days from one ISO day to another (both calendar days, no zone). */
const daysBetween = (from: string, to: string) =>
  Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / 86_400_000);

/** The year chips: the server's choices, newest first. */
function YearChips({ years, year, onYear }: { years: number[]; year: number; onYear: (year: number) => void }) {
  return (
    <Segmented<string>
      label="Tax year"
      options={years.map((y) => ({ value: String(y), label: String(y) }))}
      value={String(year)}
      onChange={(next) => onYear(Number(next))}
    />
  );
}

/** The four tiles (decision 369): one figure and one short line each, every
 * figure the server's. */
/** A tile's line: its parts joined by " · ", each kept on one line. */
function Line({ parts }: { parts: string[] }) {
  return (
    <>
      {parts.filter(Boolean).map((part, i) => (
        <span key={part}>
          {i > 0 && " · "}
          <span className="whitespace-nowrap">{part}</span>
        </span>
      ))}
    </>
  );
}

function Tiles({ data, scope, money }: {
  data: TaxSummary;
  scope: TaxScope;
  money: (v: string | null | undefined, signed?: boolean) => string;
}) {
  const sold = data.sold;
  const soldLine = (
    <Line parts={[
      `short-term ${money(sold.short_term_gain, true)}`,
      `long-term ${money(sold.long_term_gain, true)}`,
      sold.without_term > 0 ? plural(sold.without_term, "lot with no term", "lots with no term") : "",
      sold.without_gain > 0 ? plural(sold.without_gain, "lot without a gain", "lots without a gain") : "",
    ]} />
  );
  const income = data.income;
  const incomeLine = (
    <Line parts={[
      `dividends ${money(income.dividends)}`,
      `interest ${money(income.interest)}`,
      income.uncategorized_rows > 0
        ? `${plural(income.uncategorized_rows, "uncategorized row", "uncategorized rows")} not counted`
        : "",
    ]} />
  );
  // Each tile, and the four together as the whole tab, can be asked about
  // (decision 331): the anchor names the scope, the year and the tile.
  const pick = (part?: Parameters<typeof taxAnchor>[2]) => taxAnchor(scope, data.year, part);
  return (
    <Pickable anchor={pick()} label={`Tax view for ${data.year}`}>
      <section aria-label="Tax figures" className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Pickable anchor={pick("sold")} label={`Sold in ${data.year} · ${money(sold.gain, true)}`}>
          <StatTile className={TILE} label={`Sold in ${data.year}`} value={money(sold.gain, true)}
            tone={toneOf(sold.gain)} hint={soldLine} />
        </Pickable>
        <Pickable anchor={pick("unsold")} label={`Not sold yet · ${money(data.not_sold.gain, true)}`}>
          <StatTile className={TILE} label="Not sold yet" value={money(data.not_sold.gain, true)}
            tone={toneOf(data.not_sold.gain)}
            hint={<Line parts={[
              `short-term ${money(data.not_sold.short_term_gain, true)}`,
              `long-term ${money(data.not_sold.long_term_gain, true)}`,
            ]} />} />
        </Pickable>
        <Pickable anchor={pick("income")} label={`Dividends and interest in ${data.year} · ${money(income.total)}`}>
          <StatTile className={TILE} label={`Dividends and interest in ${data.year}`} value={money(income.total)}
            hint={incomeLine} />
        </Pickable>
        <Pickable anchor={pick("losses")} label={`Losses you could use · ${money(data.losses.gain)}`}>
          <StatTile className={TILE} label="Losses you could use" value={money(data.losses.gain)}
            tone={toneOf(data.losses.gain)}
            hint={data.losses.lots > 0
              ? `${plural(data.losses.lots, "lot is", "lots are")} worth less than cost`
              : "no lot is worth less than cost"} />
        </Pickable>
      </section>
    </Pickable>
  );
}

/** "Turning long-term soon": lots long from within 90 days, soonest first;
 * each opens its holding. */
function TurningLong({ data, scope, money }: {
  data: TaxSummary;
  scope: TaxScope;
  money: (v: string | null | undefined, signed?: boolean) => string;
}) {
  const [all, setAll] = useState(false);
  const lots = all ? data.turning_long : data.turning_long.slice(0, SOON_SHOWN);
  return (
    <Pickable anchor={taxAnchor(scope, data.year, "turning_long")} label="Turning long-term soon">
      <Card role="region" aria-label="Turning long-term soon" className="space-y-2 px-3 py-3">
        <h2 className="text-base font-semibold">Turning long-term soon</h2>
        <ul className="divide-y divide-border">
          {lots.map((lot) => (
            // Each row is the lot itself (the existing `lot` kind).
            <Pickable key={lot.lot_id} anchor={lotAnchor(lot.account_id, lot.symbol, lot.lot_id)}
              label={`${lot.symbol} lot of ${formatDate(lot.acquired_on)} · ${money(lot.gain, true)}`}>
              <li className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 py-1.5 text-sm">
                <Link to={holdingPath(lot.account_id, lot.symbol)} className={holdingLinkStyle}>{lot.symbol}</Link>
                <span className="text-muted-foreground">{lot.account_name}</span>
                <span className="tabular-nums">{fmtQuantity(lot.quantity)} shares</span>
                <span className={cn("tabular-nums", toneClass(lot.gain))}>{money(lot.gain, true)}</span>
                <span className="ml-auto text-muted-foreground">
                  long-term from {formatDate(lot.long_from)} · in {plural(daysBetween(data.as_of, lot.long_from), "day", "days")}
                </span>
              </li>
            </Pickable>
          ))}
        </ul>
        {!all && data.turning_long.length > SOON_SHOWN && (
          <Button type="button" variant="ghost" size="sm" onClick={() => setAll(true)}>
            Show all {data.turning_long.length}
          </Button>
        )}
      </Card>
    </Pickable>
  );
}

function SaleRow({ sale, year, money, wash, account }: {
  sale: TaxSale;
  year: number;
  money: (v: string | null | undefined, signed?: boolean) => string;
  wash: boolean;
  account: boolean;
}) {
  return (
    <Pickable anchor={saleAnchor(sale, year)}
      label={`${fmtQuantity(sale.quantity)} ${sale.symbol} sold ${formatDate(sale.disposed_on)} · ${money(sale.realized_gain, true)}`}>
      <tr className="hover:bg-muted/50">
        <Td>{formatDate(sale.disposed_on)}</Td>
        <Td>
          <Link to={holdingPath(sale.account_id, sale.symbol)} className={holdingLinkStyle}>{sale.symbol}</Link>
        </Td>
        {account && <Td className="text-muted-foreground">{sale.account_name}</Td>}
        <Td className={NUM}>{fmtQuantity(sale.quantity)}</Td>
        <Td className={NUM}>{money(sale.proceeds)}</Td>
        <Td className={NUM}>
          {money(sale.cost_basis)}
          {sale.cost_source === "average" && <span className="block text-xs text-muted-foreground">average cost</span>}
        </Td>
        <Td className={cn(NUM, toneClass(sale.realized_gain))}>{money(sale.realized_gain, true)}</Td>
        <Td>{sale.term ? TERM_LABEL[sale.term] : "—"}</Td>
        {wash && <Td className={NUM}>{sale.wash_sale_adjustment ? money(sale.wash_sale_adjustment) : "—"}</Td>}
        <Td className="text-muted-foreground">{sale.acquired_on ? formatDate(sale.acquired_on) : "—"}</Td>
      </tr>
    </Pickable>
  );
}

function TotalRow({ term, total, money, wash, account, scope, year }: {
  term: keyof typeof TOTAL_LABEL;
  total: TaxTermTotal;
  money: (v: string | null | undefined, signed?: boolean) => string;
  wash: boolean;
  account: boolean;
  scope: TaxScope;
  year: number;
}) {
  return (
    <Pickable anchor={taxAnchor(scope, year, "sold_table")} label={`Sold in ${year} · ${TOTAL_LABEL[term]} totals`}>
      <tr className="font-medium">
        <Th scope="row" colSpan={account ? 4 : 3} className="text-foreground">
          {TOTAL_LABEL[term]}
          {total.without_gain > 0 && (
            <span className="ml-2 text-xs font-normal text-muted-foreground">
              {plural(total.without_gain, "lot without a gain", "lots without a gain")}
            </span>
          )}
        </Th>
        <Td className={NUM}>{money(total.proceeds)}</Td>
        <Td className={NUM}>{money(total.cost_basis)}</Td>
        <Td className={cn(NUM, toneClass(total.realized_gain))}>{money(total.realized_gain, true)}</Td>
        <Td />
        {wash && <Td className={NUM}>{money(total.wash_sale_adjustment)}</Td>}
        <Td />
      </tr>
    </Pickable>
  );
}

/** "Sold in <year>": every lot sold across the taxable accounts, its totals
 * by term, the broker's wash-sale figures when there are any, and when each
 * feed account's lots were last imported (its sales come only from them). */
function SoldCard({ scope, year, money }: {
  scope: TaxScope;
  year: number;
  money: (v: string | null | undefined, signed?: boolean) => string;
}) {
  const query = useInfiniteQuery(taxSalesQuery(scope, year));
  const [importing, setImporting] = useState<{ account: string; trigger: HTMLElement } | null>(null);
  const first = query.data?.pages[0];
  const rows = query.data?.pages.flatMap((p) => p.rows) ?? [];
  const totals = first?.totals;
  const wash = !!totals && Object.values(totals).some((t) => moneySign(t.wash_sale_adjustment) !== 0);
  const terms = (["short", "long", "unknown"] as const).filter((t) => totals && totals[t].rows > 0);
  // One account's page needs no Account column.
  const account = !scope.account;
  return (
    <Card role="region" aria-label={`Sold in ${year}`} className="space-y-3 px-2 py-3 sm:px-3">
      <h2 className="mx-1 text-base font-semibold">Sold in {year}</h2>
      {query.error && <ErrorText>{`Could not load the sales: ${query.error.message}`}</ErrorText>}
      {first && first.feed_accounts.length > 0 && (
        <ul aria-label="Lots from the broker" className="mx-1 space-y-1 text-sm">
          {first.feed_accounts.map((f) => (
            <li key={f.account_id} className="flex flex-wrap items-center gap-x-3">
              <span>
                {f.name}:{" "}
                {f.lots_as_of
                  ? `lots imported from the broker as of ${formatDate(f.lots_as_of)}`
                  : "no lots imported from the broker"}
              </span>
              <Button type="button" variant="ghost" size="sm" className="h-auto px-1 py-0 text-primary"
                onClick={(event) => setImporting({ account: f.account_id, trigger: event.currentTarget })}>
                Import lots
              </Button>
            </li>
          ))}
        </ul>
      )}
      {first && rows.length === 0 && (
        <p className="mx-1 text-sm text-muted-foreground">Nothing was sold in a taxable account in {year}.</p>
      )}
      {rows.length > 0 && totals && (
        <Table aria-label={`Sold in ${year}`}>
          <thead>
            <tr>
              <Th scope="col">Sold</Th>
              <Th scope="col">Holding</Th>
              {account && <Th scope="col">Account</Th>}
              <Th scope="col" className={NUM}>Shares</Th>
              <Th scope="col" className={NUM}>Proceeds</Th>
              <Th scope="col" className={NUM}>Cost basis</Th>
              <Th scope="col" className={NUM}>Gain</Th>
              <Th scope="col">Term</Th>
              {wash && <Th scope="col" className={NUM}>Wash sale</Th>}
              <Th scope="col">Bought</Th>
            </tr>
          </thead>
          <tbody>
            {rows.map((sale) => <SaleRow key={sale.id} sale={sale} year={year} money={money} wash={wash} account={account} />)}
          </tbody>
          <tfoot>
            {terms.map((term) => (
              <TotalRow key={term} term={term} total={totals[term]} money={money} wash={wash} account={account}
                scope={scope} year={year} />
            ))}
          </tfoot>
        </Table>
      )}
      {query.hasNextPage && (
        <Button type="button" variant="ghost" size="sm" disabled={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}>
          Show more
        </Button>
      )}
      <p className="mx-1 text-xs text-muted-foreground">Purser estimates no tax. File from your broker&apos;s 1099-B.</p>
      {importing && (
        <LotImportDialog accountId={importing.account} trigger={importing.trigger} onClose={() => setImporting(null)} />
      )}
    </Card>
  );
}

/** The Tax tab (#1346, decision 369), on the Investments page and a taxable
 * account's page: for the taxable accounts in the scope, the tiles, the
 * accounts left out, the lots turning long-term soon, what is not sold yet
 * (NotSold.tsx) and the year's sales with their Form 8949 CSV. Every figure comes from the server's reads
 * (`/investments/tax`, `/investments/tax/sales`); the tab only formats.
 * `year` none is this year. */
export function TaxTab({ scope, year, onYear, currency = "USD" }: {
  scope: TaxScope;
  year?: number;
  onYear: (year: number) => void;
  currency?: string;
}) {
  const summary = useQuery(taxSummaryQuery(scope, year));
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const [selling, setSelling] = useState<HTMLElement | null>(null);
  const money = (value: string | null | undefined, signed = false) =>
    formatMoney(value, { currency, ...(signed ? { signDisplay: "always" as const } : {}) });
  const exportCsv = async (shown: number) => {
    setExporting(true);
    setExportError(null);
    try {
      await downloadSalesCsv(scope, shown);
    } catch (error) {
      setExportError(error instanceof Error ? error.message : errorDetail(error));
    } finally {
      setExporting(false);
    }
  };
  return (
    <QueryState query={summary} what="the tax figures">
      {(data) => (
        <div className={cn("space-y-5 transition-opacity", summary.isPlaceholderData && "opacity-50")}
          aria-busy={summary.isPlaceholderData || undefined}>
          {data.accounts.length === 0 ? (
            <h2 className="text-base font-semibold">No taxable accounts</h2>
          ) : (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
              <YearChips years={data.years} year={data.year} onYear={onYear} />
              <span className="ml-auto flex gap-2">
                <Button type="button" variant="outline" size="sm"
                  onClick={(event) => setSelling(event.currentTarget)}>
                  What if I sell…
                </Button>
                <Button type="button" variant="outline" size="sm" disabled={exporting}
                  onClick={() => void exportCsv(data.year)}>
                  Export CSV
                </Button>
              </span>
            </div>
          )}
          {exportError && <ErrorText>{`Could not export the sales: ${exportError}`}</ErrorText>}
          {data.left_out.length > 0 && (
            <p className="text-sm text-muted-foreground">
              Left out:{" "}
              {data.left_out.map((a) => `${a.name} (${taxTreatmentLabel(a.tax_treatment).toLowerCase()})`).join(" · ")}
            </p>
          )}
          {selling && (
            <SellEstimateDialog scope={scope} trigger={selling} currency={currency} onClose={() => setSelling(null)} />
          )}
          {data.accounts.length > 0 && (
            <>
              <Tiles data={data} scope={scope} money={money} />
              {data.turning_long.length > 0 && <TurningLong data={data} scope={scope} money={money} />}
              <NotSoldCard scope={scope} year={data.year} currency={currency} />
              <SoldCard scope={scope} year={data.year} money={money} />
            </>
          )}
        </div>
      )}
    </QueryState>
  );
}
