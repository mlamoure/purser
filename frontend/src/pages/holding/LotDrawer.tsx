import { useEffect, useId, useRef, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import { Link } from "react-router-dom";
import type { components } from "../../api/schema";
import { GainText, holdingLinkStyle } from "../../components/HoldingLinks";
import { QueryState } from "../../components/QueryState";
import { StatTile } from "../../components/StatTile";
import { Badge, Button, ErrorText } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import { fmtQuantity } from "../Positions";
import { NamedBy, Rename } from "./Name";
import { useAgentUi } from "../../agent-ui/AgentProvider";
import type { LotAnchor } from "../../agent-ui/holdingAnchors";
import { VOID_CLOSED_CONFIRM, useVoidClosedLot } from "./closedLots";

type Lot = components["schemas"]["LotDetailOut"];
type Disposition = components["schemas"]["DispositionOut"];

const ACQUISITION: Record<string, string> = {
  buy: "Buy",
  rsu_vest: "RSU vest",
  plan_purchase: "Plan purchase",
  espp_purchase: "ESPP purchase",
  transfer_in: "Transfer in",
  drip: "Dividend reinvestment",
  gift: "Gift",
  unknown: "Unknown source",
};

const SELECTION: Record<string, string> = {
  fifo: "First in, first out",
  lifo: "Last in, first out",
  hifo: "Highest cost first",
  specific: "Lot chosen by name (specific lot)",
};

export function lotSource(value: string) {
  return ACQUISITION[value] ?? ACQUISITION.unknown;
}

export function LotTerm({ term, longOn }: { term: "short" | "long"; longOn?: string | null }) {
  return (
    <>
      <Badge>{term === "long" ? "Long" : "Short"}</Badge>
      {longOn && <div className="mt-0.5 text-xs text-muted-foreground">long {formatDate(longOn)}</div>}
    </>
  );
}

export function LotDrawer({ selection, accountId, accountName, symbol, currency, onClose, ask, readOnly = false }: {
  selection: { id: string; trigger: HTMLButtonElement };
  /** The lot to ask the agent about (#1341 2c). */
  ask?: LotAnchor;
  accountId: string;
  accountName: string;
  symbol: string;
  currency: string;
  onClose: () => void;
  /** A closed account: nothing to void. */
  readOnly?: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const heading = useId();
  const { id, trigger } = selection;
  const agent = useAgentUi();
  const lot = useQuery({
    queryKey: ["lot", id],
    queryFn: async () => {
      const { data, error } = await api.GET("/lots/{lot_id}", { params: { path: { lot_id: id } } });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  useEffect(() => {
    const panel = dialog.current;
    if (!panel) return;
    panel.showModal();
    closeButton.current?.focus();
    return () => {
      panel.close();
      if (trigger.isConnected) trigger.focus();
    };
  }, [trigger]);
  return (
    <dialog
      ref={dialog}
      aria-labelledby={heading}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      className="fixed inset-0 m-0 ml-auto h-dvh max-h-none w-full max-w-none overflow-y-auto overscroll-contain border-l border-border bg-card p-0 text-card-foreground shadow-lg backdrop:bg-foreground/40 sm:w-[32rem]"
    >
      <div className="space-y-5 p-4 sm:p-6">
        <header className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">{symbol} · {accountName}</p>
            <h2 id={heading} className="text-xl font-semibold">
              {lot.data ? `Lot acquired ${formatDate(lot.data.acquired_on)}` : "Lot details"}
            </h2>
            {lot.data && (
              <>
                <div className="flex flex-wrap items-start gap-2 text-sm text-muted-foreground">
                  {(lot.data.acquisition !== "unknown" || lot.data.plan) && (
                    <>
                      <span>{[lot.data.acquisition !== "unknown" && lotSource(lot.data.acquisition), lot.data.plan]
                        .filter(Boolean).join(" · ")}</span>
                      <span>·</span>
                    </>
                  )}
                  <div><LotTerm term={lot.data.term} longOn={lot.data.long_on} /></div>
                </div>
                {lot.data.status !== "voided" && (
                  <div className="flex flex-wrap items-center gap-x-2">
                    <NamedBy source={lot.data.plan_source} on={lot.data.plan_named_on} />
                    <Rename name={lot.data.plan} what="lot" save={async (plan) => {
                      const { error } = await api.PATCH("/lots/{lot_id}", { params: { path: { lot_id: id } }, body: { plan } });
                      if (error) throw new Error(errorDetail(error));
                    }} />
                  </div>
                )}
              </>
            )}
          </div>
          <div className="flex shrink-0 flex-wrap items-center justify-end gap-1">
            {ask && agent?.canAsk && agent.summary && (
              // The drawer is modal: asking closes it and opens the request
              // at the lot's row.
              <Button type="button" variant="outline" size="sm" className="border-agent-border text-agent"
                onClick={() => {
                  const label = `Lot · ${symbol} · ${lot.data ? formatDate(lot.data.acquired_on) : "lot"}`;
                  onClose();
                  agent.startConversation([{ anchor: ask, label, element: trigger }], "question", undefined, trigger);
                }}>
                Ask {agent.summary.agent.name}
              </Button>
            )}
            <Button ref={closeButton} type="button" variant="ghost" className="min-h-11 shrink-0 px-2"
              onClick={onClose}>
              <X aria-hidden="true" className="size-4" /> Close
            </Button>
          </div>
        </header>
        <QueryState query={lot} what="lot">
          {(data) => <DrawerContent lot={data} accountId={accountId} currency={currency} readOnly={readOnly} />}
        </QueryState>
      </div>
    </dialog>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex justify-between gap-3 border-b border-border py-2 last:border-b-0">
      <dt className="text-muted-foreground">{label}</dt><dd className="text-right tabular-nums">{children}</dd>
    </div>
  );
}

const tile = "rounded-lg bg-muted/50 px-3 py-2";
const small = "text-xs text-muted-foreground";

function DrawerContent({ lot, accountId, currency, readOnly }: {
  lot: Lot;
  accountId: string;
  currency: string;
  readOnly: boolean;
}) {
  const money = (value: string | null | undefined) => formatMoney(value, { currency });
  const { opening, vest } = lot;
  const openedOn = opening?.occurred_on ?? vest?.date ?? lot.acquired_on;
  const price = opening?.price ?? vest?.price;
  return (
    <>
      <section aria-label="Lot totals" className="grid grid-cols-2 gap-2 sm:gap-3">
        <StatTile className={tile} label="Shares left" value={fmtQuantity(lot.remaining)}
          hint={lot.opened_quantity != null && `of ${fmtQuantity(lot.opened_quantity)} acquired`} />
        <StatTile className={tile} label="Cost basis left" value={money(lot.remaining_basis)}
          hint={lot.current_basis_per_share != null && `${money(lot.current_basis_per_share)} a share`} />
        <StatTile className={tile} label="Value" value={money(lot.market_value)} />
        <StatTile className={tile} label="Unrealized gain"
          value={<GainText amount={lot.unrealized_gain} pct={lot.gain_pct} currency={currency} showPercentOnPhone />} />
      </section>
      <section aria-label="How it opened">
        <h3 className="text-sm font-semibold">How it opened</h3>
        <dl className="text-sm">
          {opening?.kind === "buy" && (
            <>
              <Fact label="Shares">{fmtQuantity(opening.quantity)}</Fact>
              <Fact label="Price">{money(opening.price)}</Fact>
              <Fact label="Fees">{money(opening.fees)}</Fact>
            </>
          )}
          {vest && (
            <>
              <Fact label="Vested">{fmtQuantity(vest.gross)} units</Fact>
              <Fact label="Withheld for tax">{fmtQuantity(vest.withheld)} shares</Fact>
              <Fact label="Delivered into this lot">{fmtQuantity(vest.delivered)} shares</Fact>
              <Fact label="Price at vest (fair market value)">{money(vest.price)}</Fact>
            </>
          )}
          {!opening && !vest && <Fact label="Shares in the broker’s capture">{fmtQuantity(lot.quantity)}</Fact>}
          <Fact label="Cost basis">{money(lot.cost_basis)}</Fact>
          {(lot.external_ref || lot.external_ref_withheld) && (
            <Fact label="Broker's lot reference">
              {lot.external_ref_withheld ? <span aria-label="Withheld">••••</span> : lot.external_ref}
            </Fact>
          )}
        </dl>
      </section>
      <section aria-label="History" className="space-y-2">
        <h3 className="text-sm font-semibold">History</h3>
        <ol className="space-y-3 border-l border-border pl-3">
          <li>
            <div className="text-sm font-medium">{formatDate(openedOn)} · {opening?.kind === "buy"
              ? "Opened by the buy" : vest ? "Opened by the vest" : "Opened"}</div>
            {lot.opened_quantity != null && (
              <div className={small}>+{fmtQuantity(lot.opened_quantity)} shares{price != null && ` at ${money(price)}`} · basis {money(lot.cost_basis)}</div>
            )}
          </li>
          {lot.disposition_rows.filter((row) => row.live).map((row) => row.origin === "capture" ? (
            <ClosedLotItem key={row.id} row={row} accountId={accountId} currency={currency} readOnly={readOnly} />
          ) : (
            <li key={row.id}>
              <div className="text-sm font-medium">{formatDate(row.disposed_on)} · {row.event_kind === "sell"
                ? "Sold" : "Transferred out"} {fmtQuantity(row.quantity)} shares</div>
              <div className={small}>{SELECTION[row.method] ?? row.method}{row.price != null && ` · ${money(row.price)} a share`}</div>
              <div className={small}>
                Proceeds {money(row.proceeds)} · basis {money(row.cost_basis)} · gain{" "}
                <GainText amount={row.realized_gain} pct={null} currency={currency} />
                {row.term && `, ${row.term === "long" ? "long-term" : "short-term"}`}
              </div>
              {row.transaction_id && (
                <Link className={`${holdingLinkStyle} text-sm`} to={`/accounts/${accountId}?transaction=${row.transaction_id}`}>
                  Open the sale in the register
                </Link>
              )}
            </li>
          ))}
        </ol>
      </section>
      <p className="border-t border-border pt-3 text-xs text-muted-foreground">
        Lots come from your broker&apos;s lot list and from the buys, vests and sales recorded for this account.
      </p>
    </>
  );
}

/** A closed lot a capture drew from this lot (decision 366): the broker's
 * figures, the capture it came with, and Void. It moved no shares and no
 * cash, so it has no register row. */
function ClosedLotItem({ row, accountId, currency, readOnly }: {
  row: Disposition;
  accountId: string;
  currency: string;
  readOnly: boolean;
}) {
  const money = (value: string | null | undefined) => formatMoney(value, { currency });
  const voidRow = useVoidClosedLot();
  const captures = useQuery({
    queryKey: ["captures", accountId, "lots"],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/captures", {
        params: { path: { account_id: accountId }, query: { kind: "lots", limit: 200 } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const asOf = captures.data?.find((capture) => capture.id === row.capture_id)?.as_of;
  return (
    <li>
      <div className="text-sm font-medium">{formatDate(row.disposed_on)} · {row.proceeds == null
        ? "Transferred out" : "Sold"} {fmtQuantity(row.quantity)} shares</div>
      <div className={small}>{asOf ? `Closed lot from the capture of ${formatDate(asOf)}` : "Closed lot from a capture"}</div>
      <div className={small}>
        {row.proceeds == null ? "No sale" : `Proceeds ${money(row.proceeds)}`} · basis {money(row.cost_basis)} · gain{" "}
        <GainText amount={row.realized_gain} pct={null} currency={currency} />
        {row.term && `, ${row.term === "long" ? "long-term" : "short-term"}`}
        {row.wash_sale_adjustment != null && ` · wash sale ${money(row.wash_sale_adjustment)}`}
      </div>
      {!readOnly && (
        <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" disabled={voidRow.isPending}
          onClick={() => { if (window.confirm(VOID_CLOSED_CONFIRM)) voidRow.mutate(row.id); }}>
          Void
        </Button>
      )}
      {voidRow.error && <ErrorText>{voidRow.error.message}</ErrorText>}
    </li>
  );
}
