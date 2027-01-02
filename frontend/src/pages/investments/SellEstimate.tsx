import { useEffect, useId, useRef, useState } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { useAgentUi } from "../../agent-ui/AgentProvider";
import { sellEstimateAnchor } from "../../agent-ui/taxAnchors";
import { LotImportDialog } from "../../components/LotImportDialog";
import { Segmented } from "../../components/Segmented";
import { StatTile } from "../../components/StatTile";
import { Button, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneySign } from "../../lib/money";
import { toneOf } from "../../lib/performance";
import {
  sellEstimateQuery,
  taxUnsoldQuery,
  type SellEstimate,
  type SellEstimateBody,
  type SellMethod,
  type TaxHolding,
  type TaxScope,
} from "../../lib/tax";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { cn } from "../../lib/utils";
import { fmtQuantity } from "../Positions";

type Way = SellMethod | "choose";

/** The prototype's words for the methods, in its order, then the lots named. */
const WAYS: { value: Way; label: string }[] = [
  { value: "fifo", label: "First bought" },
  { value: "hifo", label: "Highest cost" },
  { value: "lifo", label: "Last bought" },
  { value: "choose", label: "Choose lots" },
];
const WAY_NAMES: Record<string, string> = {
  fifo: "First bought", hifo: "Highest cost", lifo: "Last bought", specific: "Lots named",
};
const UNALLOCATED = "unallocated";
/** The most pieces a request about a sale carries (the anchor's limit). */
const MAX_PIECES = 50;
const NUM = "text-right tabular-nums";
const TILE = "rounded-lg bg-muted/50 px-3 py-2";

/** Shares as typed: digits with at most one decimal point. */
const isShares = (value: string) => /^\d+(\.\d+)?$/.test(value.trim()) && /[1-9]/.test(value);

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

type LotPage = { lots: { id: string; acquired_on: string; plan: string | null; remaining: string }[] };

/** Why a holding has no estimate, or null when it can have one. */
function noEstimate(holding: TaxHolding): string | null {
  if (!holding.position_id || holding.lot_count === 0) return "No lots";
  if (moneySign(holding.over_count) > 0) return "Its lots hold more than the account reports";
  return null;
}

/** "What if I sell" (#1347, decision 371), the prototype's dialog: pick a
 * holding of the taxable accounts in the scope, the shares and which shares
 * (a method, or the lots named), and see what the sale would draw, at the
 * latest close. POST /positions/{id}/sell-estimate answers every figure and
 * records nothing; the dialog only formats. "Ask … about this sale" hands the
 * scenario to the person's agent, question mode. */
export function SellEstimateDialog({ scope, trigger, onClose, currency = "USD" }: {
  scope: TaxScope;
  /** Where focus returns when the dialog closes. */
  trigger?: HTMLElement | null;
  onClose: () => void;
  currency?: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const agent = useAgentUi();
  const holdings = useInfiniteQuery(taxUnsoldQuery(scope, "holding"));
  const [picked, setPicked] = useState<TaxHolding | null>(null);
  const [shares, setShares] = useState("");
  const [way, setWay] = useState<Way | null>(null);
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [importing, setImporting] = useState<{ holding: TaxHolding; trigger: HTMLElement } | null>(null);
  const money = (value: string | null | undefined, signed = false) =>
    formatMoney(value, { currency, ...(signed ? { signDisplay: "always" as const } : {}) });

  useEffect(() => {
    const panel = dialog.current;
    if (!panel) return;
    panel.showModal();
    return () => {
      panel.close();
      if (trigger?.isConnected) trigger.focus();
    };
  }, [trigger]);

  // Every holding, page after page (200 a page).
  useEffect(() => {
    if (holdings.hasNextPage && !holdings.isFetchingNextPage) void holdings.fetchNextPage();
  }, [holdings]);
  const rows = holdings.data?.pages.flatMap((page) => page.holdings) ?? [];
  const holding = picked ?? rows.find((row) => noEstimate(row) === null) ?? null;
  const position = holding && noEstimate(holding) === null ? holding.position_id ?? null : null;

  // The account's own method is where the choice starts (decision 370).
  const account = useQuery({
    queryKey: ["account", holding?.account_id],
    enabled: !!holding,
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}", {
        params: { path: { account_id: holding!.account_id } },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
  });
  const chosenWay: Way = way ?? ((account.data?.lot_method as SellMethod | undefined) ?? "fifo");

  // The first ask learns the holding's shares: first in never refuses for a
  // lot with no cost, and the whole count asks for every lot.
  const counts = useQuery({
    ...sellEstimateQuery(position ?? "", { quantity: holding?.quantity ?? "0", method: "fifo" }),
    // Never the holding before's answer: it would fill Shares with its count.
    placeholderData: undefined,
    enabled: !!position && !!holding?.quantity,
  });
  // Once per holding, the shares field starts at what its lots hold.
  const [filled, setFilled] = useState<string | null>(null);
  useEffect(() => {
    if (!counts.data || counts.isPlaceholderData || !position || filled === position) return;
    setFilled(position);
    setShares(fmtQuantity(counts.data.lot_shares));
  }, [counts.data, counts.isPlaceholderData, position, filled]);

  const lots = useQuery({
    queryKey: ["position-lots", position, "sell-estimate"],
    enabled: !!position && chosenWay === "choose",
    queryFn: async (): Promise<LotPage> => {
      const { data, error } = await api.GET("/positions/{position_id}/lots", {
        params: { path: { position_id: position! }, query: { limit: 200 } },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data as LotPage;
    },
  });

  const pieces = Object.entries(chosen)
    .filter(([, value]) => value.trim() !== "")
    .map(([lot_id, quantity]) => ({ lot_id, quantity: quantity.trim() }));
  const tooMany = chosenWay === "choose" && pieces.length > MAX_PIECES;
  const body: SellEstimateBody | null = !isShares(shares) || tooMany
    ? null
    : chosenWay === "choose"
      ? pieces.length && pieces.every((p) => isShares(p.quantity)) ? { quantity: shares.trim(), lots: pieces } : null
      : { quantity: shares.trim(), method: chosenWay };
  const asked = useDebouncedValue(body, 300);
  const estimate = useQuery({
    ...sellEstimateQuery(position ?? "", asked ?? { quantity: "0" }),
    enabled: !!position && !!asked,
  });
  // A kept answer for another holding is never shown (keepPreviousData only
  // smooths typing within one holding).
  const found = estimate.data && estimate.data.position_id === position ? estimate.data : undefined;
  const counted = counts.data;
  // The scenario on screen is the one asked: the agent gets what was shown,
  // a refusal included (the request carries it as a fact).
  const settled = !!asked && JSON.stringify(asked) === JSON.stringify(body);
  const summary = found
    ? found.terms == null
      ? "Estimate: no close yet, so no proceeds or gain."
      : `Proceeds ${formatMoney(found.proceeds, { currency })}, short-term gain ${
        money(found.terms.short.gain, true)}, long-term gain ${money(found.terms.long.gain, true)}`
    : "";
  const queryClient = useQueryClient();

  const pick = (row: TaxHolding) => {
    setPicked(row);
    setShares("");
    setWay(null);
    setChosen({});
  };

  const askAgent = () => {
    if (!agent || !position || !holding || !asked) return;
    const how = asked.lots ? { lots: asked.lots.map((l) => ({ lot_id: l.lot_id, quantity: String(l.quantity) })) }
      : { method: (asked.method ?? "fifo") as SellMethod };
    const anchor = sellEstimateAnchor(position, String(asked.quantity), how);
    const label = `What if I sell ${fmtQuantity(String(asked.quantity))} ${holding.symbol} · ${
      WAY_NAMES[asked.lots ? "specific" : asked.method ?? "fifo"]} · ${holding.account_name}`;
    // The dialog is modal: it closes first, so the popover is not behind it.
    const returnTo = trigger ?? null;
    onClose();
    agent.startConversation([{ anchor, label, element: returnTo }], "question", undefined, returnTo);
  };

  return (
    <dialog
      ref={dialog}
      aria-labelledby={heading}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      className="m-auto w-[calc(100%-2rem)] max-w-2xl rounded-lg border border-border bg-card p-0 text-card-foreground shadow-lg backdrop:bg-foreground/40"
    >
      <div className="space-y-4 p-4 sm:p-5">
        <header className="flex items-start justify-between gap-3">
          <h2 id={heading} className="text-lg font-semibold">What if I sell</h2>
          <Button type="button" variant="ghost" className="min-h-11 shrink-0 px-2" onClick={onClose}>
            <X aria-hidden="true" className="size-4" /> Close
          </Button>
        </header>

        {holdings.error && <ErrorText>{`Could not load the holdings: ${holdings.error.message}`}</ErrorText>}
        {holdings.data && rows.length === 0 && (
          <p className="text-sm text-muted-foreground">No holdings in a taxable account.</p>
        )}
        {rows.length > 0 && (
          <div role="group" aria-label="Holding" className="space-y-1.5">
            <span className="text-xs font-medium text-muted-foreground">Holding</span>
            <div className="flex flex-wrap gap-1.5">
              {rows.map((row) => {
                const why = noEstimate(row);
                const key = `${row.account_id}:${row.symbol}`;
                const on = holding && `${holding.account_id}:${holding.symbol}` === key;
                return (
                  <span key={key} className="inline-flex items-center gap-1">
                    <Button type="button" size="sm" variant={on ? "default" : "outline"} aria-pressed={!!on}
                      disabled={!!why} onClick={() => pick(row)}>
                      {row.symbol} · {row.account_name}
                    </Button>
                    {why && (
                      <span className="text-xs text-muted-foreground">
                        {why}{" "}
                        <Button type="button" variant="ghost" size="sm" className="h-auto px-1 py-0 text-primary"
                          onClick={(event) => setImporting({ holding: row, trigger: event.currentTarget })}>
                          Import lots
                        </Button>
                      </span>
                    )}
                  </span>
                );
              })}
            </div>
          </div>
        )}

        {position && (
          <div className="flex flex-wrap items-end gap-4">
            <div className="flex flex-col gap-1">
              <Label htmlFor={`${heading}-shares`} className="text-xs text-muted-foreground">Shares</Label>
              <Input id={`${heading}-shares`} inputMode="decimal" className="h-9 w-32 text-right tabular-nums"
                aria-invalid={(shares !== "" && !isShares(shares)) || undefined}
                value={shares} onChange={(event) => setShares(event.target.value)} />
            </div>
            <div className="flex flex-col gap-1">
              <span className="text-xs text-muted-foreground">Which shares</span>
              <Segmented label="Which shares" options={WAYS} value={chosenWay} onChange={setWay} />
            </div>
          </div>
        )}

        {position && chosenWay === "choose" && (
          <ChooseLots lots={lots.data?.lots ?? []} notInLot={counted?.not_in_lot ?? "0"}
            chosen={chosen} onChange={setChosen} />
        )}

        {tooMany && <ErrorText>{`Name at most ${MAX_PIECES} lots in one estimate.`}</ErrorText>}
        {counts.error && counts.error.message !== estimate.error?.message && (
          <ErrorText>{counts.error.message}</ErrorText>
        )}
        {estimate.error && <ErrorText>{estimate.error.message}</ErrorText>}
        <p role="status" className="sr-only">{estimate.error ? "" : summary}</p>
        {found && !estimate.error && (
          <Result found={found} money={money} way={chosenWay} symbol={holding?.symbol ?? ""} />
        )}

        <footer className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3">
          <p className="text-xs text-muted-foreground">
            An estimate at the latest price. It records nothing and does not work out tax.
          </p>
          {agent?.canAsk && agent.summary && settled && (found || estimate.error) && (
            <Button type="button" variant="outline" size="sm" className="border-agent-border text-agent"
              onClick={askAgent}>
              Ask {agent.summary.agent.name} about this sale
            </Button>
          )}
        </footer>
      </div>
      {importing && (
        <LotImportDialog accountId={importing.holding.account_id} symbol={importing.holding.symbol}
          trigger={importing.trigger} onClose={() => {
          setImporting(null);
          // The holding may have lots now: read the holdings again.
          void queryClient.invalidateQueries({ queryKey: ["tax-unsold"] });
        }} />
      )}
    </dialog>
  );
}

/** Each open lot with a shares field, and the shares not in a lot. */
function ChooseLots({ lots, notInLot, chosen, onChange }: {
  lots: LotPage["lots"];
  notInLot: string;
  chosen: Record<string, string>;
  onChange: (next: Record<string, string>) => void;
}) {
  const field = (id: string, label: string, left: string) => (
    <tr key={id}>
      <Td>{label}</Td>
      <Td className={NUM}>{fmtQuantity(left)}</Td>
      <Td className="text-right">
        <Input aria-label={`Shares from ${label}`} inputMode="decimal" className="ml-auto h-8 w-28 text-right tabular-nums"
          value={chosen[id] ?? ""} onChange={(event) => onChange({ ...chosen, [id]: event.target.value })} />
      </Td>
    </tr>
  );
  return (
    <Table aria-label="Choose lots">
      <thead>
        <tr><Th scope="col">Lot</Th><Th scope="col" className={NUM}>Shares left</Th><Th scope="col" className={NUM}>Sell</Th></tr>
      </thead>
      <tbody>
        {lots.map((lot) => field(lot.id, [formatDate(lot.acquired_on), lot.plan].filter(Boolean).join(" · "), lot.remaining))}
        {moneySign(notInLot) > 0 && field(UNALLOCATED, "Not in a lot", notInLot)}
      </tbody>
    </Table>
  );
}

/** The tiles, the lines that say what the estimate leaves out, and the lots
 * it draws. */
function Result({ found, money, way, symbol }: {
  found: SellEstimate;
  money: (value: string | null | undefined, signed?: boolean) => string;
  way: Way;
  symbol: string;
}) {
  const dash = <span className="text-muted-foreground">—</span>;
  const gain = (value: string | null | undefined) => (value == null ? dash : money(value, true));
  const lines = [
    way !== "choose" && found.lots_only
      ? `${fmtQuantity(found.not_in_lot)} of ${fmtQuantity(found.count)} ${symbol} shares are not in a lot. This estimate draws on lots only; a sale recorded in Purser names which shares it sells.`
      : "",
    moneySign(found.beyond_lots) > 0
      ? `Only ${fmtQuantity(found.lot_shares)} shares are in lots. The estimate covers those.`
      : "",
    moneySign(found.from_tomorrow) > 0
      ? `${fmtQuantity(found.from_tomorrow)} shares are in lots captured today; a sale can draw on them from tomorrow.`
      : "",
    found.holdings_source === "feed" ? "Your broker's own lot method decides which shares a sale uses." : "",
    found.reason === "no_price" ? "No close yet: no proceeds or gain." : "",
    found.no_basis_lots > 0 ? `${plural(found.no_basis_lots, "lot has", "lots have")} no cost: left out of the gains.` : "",
  ].filter(Boolean);
  return (
    <div className="space-y-3">
      <section aria-label="Estimate" className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <StatTile className={TILE} label="Proceeds" value={found.proceeds == null ? "—" : money(found.proceeds)}
          hint={found.price == null ? undefined : `at ${money(found.price)} a share`} />
        <StatTile className={TILE} label="Short-term gain" value={gain(found.terms?.short.gain)}
          tone={toneOf(found.terms?.short.gain)} />
        <StatTile className={TILE} label="Long-term gain" value={gain(found.terms?.long.gain)}
          tone={toneOf(found.terms?.long.gain)} />
      </section>
      {lines.map((line) => <p key={line} className="text-sm text-muted-foreground">{line}</p>)}
      {(found.lots.length > 0 || found.unallocated) && (
        <Table aria-label="Lots it uses">
          <thead>
            <tr>
              <Th scope="col">Lot</Th>
              <Th scope="col" className={NUM}>Shares used</Th>
              <Th scope="col" className={NUM}>Gain</Th>
              <Th scope="col">Term</Th>
            </tr>
          </thead>
          <tbody>
            {found.lots.map((lot) => (
              <tr key={lot.lot_id}>
                <Td>{[formatDate(lot.acquired_on), lot.plan].filter(Boolean).join(" · ")}</Td>
                <Td className={NUM}>{fmtQuantity(lot.quantity)} of {fmtQuantity(lot.lot_quantity_left)}</Td>
                <Td className={cn(NUM)}>{gain(lot.gain)}</Td>
                <Td>{lot.term === "long" ? "Long" : `Short · long from ${formatDate(lot.long_from)}`}</Td>
              </tr>
            ))}
            {found.unallocated && (
              <tr>
                <Td>Not in a lot</Td>
                <Td className={NUM}>{fmtQuantity(found.unallocated.quantity)}</Td>
                <Td className={NUM}><span className="text-muted-foreground">gain unknown</span></Td>
                <Td>{dash}</Td>
              </tr>
            )}
          </tbody>
        </Table>
      )}
    </div>
  );
}
