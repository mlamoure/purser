import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { formatMoney } from "../lib/money";
import { formatDate } from "../lib/dates";
import { useLedgerToday } from "../lib/clock";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Table, Td, Th } from "../components/ui";
import { RowMenu, focusSoon, useFocusOnClose } from "../components/RowMenu";
import { QueryState } from "../components/QueryState";
import { Hint } from "../components/Tooltip";
import type { components } from "../api/schema";
import { KINDS, storedKind, symbolKey, symbolSettingsQuery, type Kind } from "../lib/symbols";

type PositionOut = components["schemas"]["PositionOut"];
type LotOut = components["schemas"]["LotOut"];

/** A decimal string in exponent notation ("0E-10", "1.000E-7") written out
 * in plain digits, by moving the decimal point in the text (no float). Any
 * other string is returned as it is. */
function withoutExponent(value: string): string {
  const m = /^(-?)(\d+)(?:\.(\d*))?[eE]([+-]?\d+)$/.exec(value);
  if (!m) return value;
  const [, sign, whole, fraction = "", exponent] = m;
  const digits = whole + fraction;
  const point = whole.length + Number(exponent);
  let out: string;
  if (point <= 0) out = `0.${"0".repeat(-point)}${digits}`;
  else if (point >= digits.length) out = digits + "0".repeat(point - digits.length);
  else out = `${digits.slice(0, point)}.${digits.slice(point)}`;
  return sign + out.replace(/^0+(?=\d)/, "");
}

/** A quantity or price without trailing zeros, as a string (no float): the
 * API sends them at ten places (#1211), "0.1234567800" shows "0.12345678"
 * and "10.0000000000" shows "10"; a figure in exponent notation ("0E-10")
 * is written out first, and a zero never shows a sign. Every holdings view
 * formats them here. */
export function fmtQuantity(value: string | null | undefined): string {
  if (value == null) return "—";
  const plain = withoutExponent(value);
  const trimmed = plain.includes(".") ? plain.replace(/0+$/, "").replace(/\.$/, "") : plain;
  return trimmed === "-0" ? "0" : trimmed;
}

/** The Positions tab of a brokerage account whose holdings are tracked by
 * hand (issue #390, decision 88): each position valued at the newest close,
 * an inline quantity editor (a `set_quantity` event), "Record buy" (a `buy`
 * event that may be the purchase of a captured lot, #639), "Record split" (a
 * `split` event, #624) and "+ position". */
export default function PositionsPanel({
  accountId,
  currency,
}: {
  accountId: string;
  /** The account's currency, which its positions are valued in. */
  currency?: string | null;
}) {
  const qc = useQueryClient();
  const [adding, setAdding] = useState(false);
  const positions = useQuery({
    queryKey: ["positions", accountId],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/positions", {
        params: { path: { account_id: accountId } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["positions", accountId] });
    qc.invalidateQueries({ queryKey: ["account", accountId] });
    // The holdings table and the balance chart read the same positions (#595).
    qc.invalidateQueries({ queryKey: ["holdings-summary", accountId] });
    qc.invalidateQueries({ queryKey: ["holdings-portfolio"] });
    qc.invalidateQueries({ queryKey: ["balance-chart", accountId] });
  };

  return (
    <Card>
      <div className="mb-4 flex items-center justify-between gap-4">
        <CardTitle className="mb-0">Positions</CardTitle>
        {!adding && (
          <Button size="sm" variant="outline" onClick={() => setAdding(true)}>
            + position
          </Button>
        )}
      </div>
      {adding && (
        <AddPosition
          accountId={accountId}
          onDone={() => {
            setAdding(false);
            refresh();
          }}
          onCancel={() => setAdding(false)}
        />
      )}
      <QueryState
        query={positions}
        what="positions"
        empty="No positions yet. Add one with + position."
      >
        {(rows) => (
          <Table>
            <thead>
              <tr>
                <Th>Symbol</Th>
                <Th className="text-right">Quantity</Th>
                <Th className="text-right">Price</Th>
                <Th className="text-right">Value</Th>
                <Th className="text-right">Gain</Th>
                <Th>Actions</Th>
              </tr>
            </thead>
            <tbody>
              {rows.map((p) => (
                <PositionRow key={p.id} p={p} currency={currency} onChange={refresh} />
              ))}
            </tbody>
          </Table>
        )}
      </QueryState>
      <p className="mt-3 text-xs text-muted-foreground">
        Each position is valued at the newest close for its symbol: a price you record, the
        daily provider fetch (Settings, Market data), or a price implied by a feed snapshot of the
        same symbol. A position with no price yet adds nothing to the balance, and neither does
        one whose value at its close is too large to store: check its share count.
      </p>
    </Card>
  );
}

function PositionRow({
  p,
  currency,
  onChange,
}: {
  p: PositionOut;
  currency?: string | null;
  onChange: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [splitting, setSplitting] = useState(false);
  const [buying, setBuying] = useState(false);
  const [quantity, setQuantity] = useState(fmtQuantity(p.quantity));
  const today = useLedgerToday();
  // Empty means "today": the ledger day may arrive after the form opens.
  const [asOf, setAsOf] = useState("");
  // The basis is sent only when typed: without one, the server keeps the
  // basis for a re-count of the same count, makes it unknown for a changed
  // count, and zero for 0 shares. The current basis is a hint, not a value
  // (prefilled, it would ride along with a sell-out or a backdated count).
  const [costBasis, setCostBasis] = useState("");
  const basisHint = p.cost_basis != null ? `Basis (now ${fmtQuantity(p.cost_basis)})` : "Basis (unknown)";
  const basisHelp = useId();
  const [error, setError] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/positions/{position_id}/events", {
        params: { path: { position_id: p.id } },
        body: {
          kind: "set_quantity",
          occurred_on: asOf || today,
          quantity: quantity.trim(),
          ...(costBasis.trim() ? { cost_basis: costBasis.trim() } : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setEditing(false);
      setError(null);
      onChange();
    },
    onError: (e) => setError(e.message),
  });
  // A position sold down to nothing can be closed: it then leaves this list
  // and stays as read-only history (the server refuses while it holds shares).
  // (A string test, like fmtQuantity: no float near a quantity.)
  const holdsNothing = p.closed_at == null && /^0+(\.0*)?$/.test(p.quantity ?? "");
  // The ⋯ button takes focus back when a form it opened closes (#1498).
  const menu = useFocusOnClose(editing || buying || splitting);
  const close = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.PATCH("/positions/{position_id}", {
        params: { path: { position_id: p.id } },
        body: { closed: true },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      onChange();
    },
    onError: (e) => setError(e.message),
  });

  return (
    <>
      <tr>
        <Td>
          <span className="font-mono font-medium">{p.symbol}</span>
          {p.kind === "crypto" && <Badge className="ml-2">crypto</Badge>}
          {p.name && <span className="ml-2 text-xs text-muted-foreground">{p.name}</span>}
        </Td>
        <Td className="text-right">
          {editing ? (
            <span className="flex flex-col items-end gap-1">
              <span className="flex justify-end gap-1">
                <Input
                  ref={focusSoon}
                  aria-label={`Quantity of ${p.symbol}`}
                  className="w-32"
                  value={quantity}
                  onChange={(e) => setQuantity(e.target.value)}
                />
                <Input
                  aria-label={`As of for ${p.symbol}`}
                  type="date"
                  className="w-36"
                  max={today}
                  value={asOf || today}
                  onChange={(e) => setAsOf(e.target.value)}
                />
                <Input
                  aria-label={`Cost basis of ${p.symbol} (total, optional)`}
                  aria-describedby={basisHelp}
                  className="w-36"
                  placeholder={basisHint}
                  value={costBasis}
                  onChange={(e) => setCostBasis(e.target.value)}
                />
              </span>
              <span id={basisHelp} className="max-w-md text-left text-xs text-muted-foreground">
                The total cost basis of the shares after this count. Left empty, a re-count of the same number of shares
                keeps the basis, a new count makes it unknown, and 0 shares have none.
              </span>
            </span>
          ) : (
            fmtQuantity(p.quantity)
          )}
        </Td>
        <Td className="text-right">
          {p.price ? (
            <Hint focusable text={[p.price_source, "close of", formatDate(p.price_as_of)].filter(Boolean).join(" ")}>
              <span>
                {fmtQuantity(p.price)}
                <span className="ml-1 text-xs text-muted-foreground">{formatDate(p.price_as_of)}</span>
              </span>
            </Hint>
          ) : (
            "—"
          )}
        </Td>
        <Td className="text-right">
          {p.market_value != null ? (
            formatMoney(p.market_value, { currency })
          ) : p.value_out_of_range ? (
            <Hint
              focusable
              text="At this close the value is too large to store, so it adds nothing to the balance. Check the share count."
            >
              <Badge variant="amber">check the share count</Badge>
            </Hint>
          ) : (
            <Badge variant="amber">no price</Badge>
          )}
          {p.stale_price && (
            <Hint focusable text="The newest close is older than the staleness threshold">
              <Badge variant="amber" className="ml-1">
                stale
              </Badge>
            </Hint>
          )}
        </Td>
        <Td className="text-right text-muted-foreground">
          {p.unrealized_gain != null ? formatMoney(p.unrealized_gain, { currency }) : "—"}
        </Td>
        <Td>
          {editing ? (
            <span className="flex gap-1">
              <Button size="sm" disabled={save.isPending || !quantity.trim()} onClick={() => save.mutate()}>
                Save
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setEditing(false)}>
                Cancel
              </Button>
            </span>
          ) : (
            // The position's own actions in one ⋯ menu (#1498, decision 418).
            <span className="flex justify-end">
              <RowMenu
                ref={menu}
                name={p.symbol}
                actions={[
                  {
                    key: "set-quantity",
                    label: "Set quantity…",
                    hint: "Record the share count on a date (a set_quantity event)",
                    opensForm: true,
                    onSelect: () => {
                      setQuantity(fmtQuantity(p.quantity));
                      setAsOf("");
                      setCostBasis("");
                      setSplitting(false);
                      setBuying(false);
                      setEditing(true);
                    },
                  },
                  ...(p.closed_at == null
                    ? [
                        {
                          key: "buy",
                          label: "Record buy…",
                          hint: "Record a purchase: the shares, and the cash it used when it came from this account",
                          opensForm: true,
                          onSelect: () => {
                            setEditing(false);
                            setSplitting(false);
                            setBuying(true);
                          },
                        },
                      ]
                    : []),
                  ...(p.closed_at == null && !holdsNothing
                    ? [
                        {
                          key: "split",
                          label: "Record split…",
                          hint: "Record a stock split: every share becomes a ratio of shares on its effective date",
                          opensForm: true,
                          onSelect: () => {
                            setEditing(false);
                            setBuying(false);
                            setSplitting(true);
                          },
                        },
                      ]
                    : []),
                  ...(holdsNothing
                    ? [
                        {
                          key: "close",
                          label: "Close",
                          hint: "This position holds nothing: close it, keeping its history read-only",
                          disabled: close.isPending,
                          onSelect: () => close.mutate(),
                        },
                      ]
                    : []),
                ]}
              />
            </span>
          )}
        </Td>
      </tr>
      {buying && (
        <tr>
          <Td colSpan={6}>
            <RecordBuy
              p={p}
              onDone={() => {
                setBuying(false);
                onChange();
              }}
              onCancel={() => setBuying(false)}
            />
          </Td>
        </tr>
      )}
      {splitting && (
        <tr>
          <Td colSpan={6}>
            <RecordSplit
              p={p}
              onDone={() => {
                setSplitting(false);
                onChange();
              }}
              onCancel={() => setSplitting(false)}
            />
          </Td>
        </tr>
      )}
      {error && (
        <tr>
          <Td colSpan={6}>
            <ErrorText>{error}</ErrorText>
          </Td>
        </tr>
      )}
    </>
  );
}

const selectClass = "h-9 rounded-md border border-border bg-card px-2 text-sm";

/** The message of a refusal: a 409 with a code carries it in `message`. */
function refusal(error: unknown): string {
  if (error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail: unknown }).detail;
    if (detail && typeof detail === "object" && "message" in detail) {
      return String((detail as { message: unknown }).message);
    }
  }
  return errorDetail(error);
}

/** A captured lot a buy may be the purchase of (decision 167): adopted from
 * a capture, live, and linked by no buy and no vest. */
function linkable(lot: LotOut, day: string): boolean {
  return (
    lot.origin === "capture" &&
    lot.acquired_on === day &&
    (lot.status === "open" || lot.status === "closed") &&
    lot.linked_by == null &&
    lot.award_vest_id == null
  );
}

function lotLabel(lot: LotOut): string {
  const parts = [`${fmtQuantity(lot.remaining)} shares`];
  if (lot.plan) parts.push(lot.plan);
  if (lot.external_ref) parts.push(lot.external_ref);
  return `Lot acquired ${formatDate(lot.acquired_on)} (${parts.join(", ")})`;
}

/** The lot select's placeholder while several lots could be the purchase. */
const CHOOSE = "choose";

/** A purchase (#639, decision 167): the shares on the trade date, and its
 * cost leaving this account's cash when it was paid from it. On a position
 * that tracks lots, a purchase whose lot a capture already holds is that lot
 * ("This purchase is lot..."): it is linked, never added beside it. "A new
 * lot" records a different purchase of that day (decision 191). */
function RecordBuy({
  p,
  onDone,
  onCancel,
}: {
  p: PositionOut;
  onDone: () => void;
  onCancel: () => void;
}) {
  const today = useLedgerToday();
  const [quantity, setQuantity] = useState("");
  const [price, setPrice] = useState("");
  const [fees, setFees] = useState("");
  const [tradeDate, setTradeDate] = useState(""); // empty means "today"
  const [fromCash, setFromCash] = useState(false);
  // undefined: not chosen yet (the one candidate is preselected); "": a new lot.
  const [lotChoice, setLotChoice] = useState<string | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const day = tradeDate || today;
  const lots = useQuery({
    queryKey: ["lots", p.id, "all"],
    enabled: p.tracks_lots,
    queryFn: async () => {
      const { data, error: err } = await api.GET(
        "/positions/{position_id}/lots",
        {
          params: {
            path: { position_id: p.id },
            query: { status: "all", limit: 200 },
          },
        },
      );
      if (err) throw new Error(errorDetail(err));
      return data;
    },
  });
  const candidates = (lots.data?.lots ?? []).filter((lot) =>
    linkable(lot, day),
  );
  // undefined: several candidates and no choice yet ("Choose…"); "": a new lot.
  const chosen =
    lotChoice !== undefined &&
    (lotChoice === "" || candidates.some((l) => l.id === lotChoice))
      ? lotChoice
      : candidates.length === 1
        ? candidates[0].id
        : candidates.length === 0
          ? ""
          : undefined;
  const record = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/positions/{position_id}/events", {
        params: { path: { position_id: p.id } },
        body: {
          kind: "buy",
          occurred_on: day,
          quantity: quantity.trim(),
          price: price.trim(),
          ...(fees.trim() ? { fees: fees.trim() } : {}),
          funded_from: fromCash ? "cash" : "none",
          ...(chosen ? { link_lot: chosen } : {}),
        },
      });
      if (err) throw new Error(refusal(err));
      return data;
    },
    onSuccess: (data) => {
      setError(null);
      const stray = data?.unallocated_before_capture ?? [];
      if (stray.length > 0) {
        // Recorded; a sale before the capture drew on no lot (decision 167).
        setNotice(
          `Recorded. ${stray.length} sale(s) between this purchase and the capture day ` +
            `(${stray.map((d) => formatDate(d.occurred_on)).join(", ")}) took shares from no ` +
            "lot: reverse and record them again to take them from this lot.",
        );
        return;
      }
      onDone();
    },
    onError: (e) => setError(e.message),
  });

  return (
    <div className="space-y-2 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-end gap-2">
        <Input
          ref={focusSoon}
          aria-label={`Shares bought of ${p.symbol}`}
          className="w-32"
          placeholder="Shares"
          value={quantity}
          onChange={(e) => setQuantity(e.target.value)}
        />
        <Input
          aria-label={`Price per share of ${p.symbol}`}
          className="w-32"
          placeholder="Price"
          value={price}
          onChange={(e) => setPrice(e.target.value)}
        />
        <Input
          aria-label={`Fees for ${p.symbol} (optional)`}
          className="w-28"
          placeholder="Fees (optional)"
          value={fees}
          onChange={(e) => setFees(e.target.value)}
        />
        <Input
          aria-label={`Trade date for ${p.symbol}`}
          type="date"
          className="w-40"
          max={today}
          value={day}
          onChange={(e) => setTradeDate(e.target.value)}
        />
        <Hint text="Untick for shares that came in without this account's cash. They count as money you added.">
          <label className="flex items-center gap-1 pb-2 text-sm">
            <input
              type="checkbox"
              checked={fromCash}
              onChange={(e) => setFromCash(e.target.checked)}
            />
            Paid with cash in this account
          </label>
        </Hint>
      </div>
      {p.tracks_lots && candidates.length > 0 && (
        <div className="flex flex-wrap items-center gap-2">
          <label className="text-sm" htmlFor={`buy-lot-${p.id}`}>
            This purchase is lot…
          </label>
          <select
            id={`buy-lot-${p.id}`}
            className={selectClass}
            value={chosen ?? CHOOSE}
            onChange={(e) => setLotChoice(e.target.value)}
          >
            {chosen === undefined && (
              <option value={CHOOSE} disabled>
                Choose…
              </option>
            )}
            {candidates.map((lot) => (
              <option key={lot.id} value={lot.id}>
                {lotLabel(lot)}
              </option>
            ))}
            <option value="">A new lot</option>
          </select>
        </div>
      )}
      <div className="flex gap-1">
        <Button
          size="sm"
          disabled={
            record.isPending ||
            !quantity.trim() ||
            !price.trim() ||
            (p.tracks_lots && lots.isLoading) ||
            chosen === undefined
          }
          onClick={() => record.mutate()}
        >
          Record buy
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        The shares count from the trade date. A purchase whose lot your
        broker&apos;s lot list already holds is that lot: linking it keeps one
        lot, and the capture&apos;s count already includes the shares (as a new
        lot, the buy is refused when a later count already holds them, and
        otherwise adds them again). The cost
        leaves this account&apos;s cash only when it was paid from it; a payroll
        plan purchase is not.
      </p>
      {notice && (
        <div className="flex items-center gap-2 text-sm" role="status">
          <span>{notice}</span>
          <Button size="sm" variant="outline" onClick={onDone}>
            Close
          </Button>
        </div>
      )}
      <ErrorText>{error}</ErrorText>
    </div>
  );
}

/** A stock split (#624, decision 127): new shares for old, effective on the
 * first day the shares trade split. Every share held the day before becomes
 * that ratio; each lot keeps its total basis and term. The broker's cash for
 * a fractional share, when it paid any, is recorded with the split. */
function RecordSplit({
  p,
  onDone,
  onCancel,
}: {
  p: PositionOut;
  onDone: () => void;
  onCancel: () => void;
}) {
  const today = useLedgerToday();
  const [numerator, setNumerator] = useState("");
  const [denominator, setDenominator] = useState("1");
  const [effective, setEffective] = useState(""); // empty means "today"
  const [cashInLieu, setCashInLieu] = useState("");
  const [lotMethod, setLotMethod] = useState("fifo");
  const [error, setError] = useState<string | null>(null);
  const whole = (v: string) => /^[1-9][0-9]*$/.test(v.trim());
  const record = useMutation({
    mutationFn: async () => {
      const lieu = cashInLieu.trim();
      const { error: err } = await api.POST("/positions/{position_id}/events", {
        params: { path: { position_id: p.id } },
        body: {
          kind: "split",
          occurred_on: effective || today,
          split_numerator: Number(numerator.trim()),
          split_denominator: Number(denominator.trim()),
          ...(lieu ? { cash_in_lieu: lieu } : {}),
          ...(lieu && p.tracks_lots ? { lot_method: lotMethod as "fifo" | "lifo" | "hifo" } : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      onDone();
    },
    onError: (e) => setError(e.message),
  });

  return (
    <div className="space-y-2 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-end gap-2">
        <Input
          ref={focusSoon}
          aria-label={`New shares for ${p.symbol}`}
          className="w-24"
          inputMode="numeric"
          placeholder="New"
          value={numerator}
          onChange={(e) => setNumerator(e.target.value)}
        />
        <span className="pb-2 text-sm text-muted-foreground">for</span>
        <Input
          aria-label={`Old shares for ${p.symbol}`}
          className="w-24"
          inputMode="numeric"
          placeholder="Old"
          value={denominator}
          onChange={(e) => setDenominator(e.target.value)}
        />
        <Input
          aria-label={`Split effective date for ${p.symbol}`}
          type="date"
          className="w-40"
          max={today}
          value={effective || today}
          onChange={(e) => setEffective(e.target.value)}
        />
        <Hint text="The cash the broker paid for the fractional share the split left, if any">
          <Input
            aria-label={`Cash in lieu for ${p.symbol} (optional)`}
            className="w-40"
            placeholder="Cash in lieu (optional)"
            value={cashInLieu}
            onChange={(e) => setCashInLieu(e.target.value)}
          />
        </Hint>
        {p.tracks_lots && cashInLieu.trim() && (
          <select
            aria-label="Lots the fractional share comes from"
            className={selectClass}
            value={lotMethod}
            onChange={(e) => setLotMethod(e.target.value)}
          >
            <option value="fifo">First in, first out</option>
            <option value="lifo">Last in, first out</option>
            <option value="hifo">Highest basis first</option>
          </select>
        )}
        <Button
          size="sm"
          disabled={record.isPending || !whole(numerator) || !whole(denominator)}
          onClick={() => record.mutate()}
        >
          Record split
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        2 new for 1 old is a 2-for-1 split; 1 new for 10 old is a reverse split. The effective
        date is the first day the shares trade split. Each lot keeps its total cost basis and
        holding period; a wrong split is undone by reversing it.
      </p>
      <ErrorText>{error}</ErrorText>
    </div>
  );
}

function AddPosition({
  accountId,
  onDone,
  onCancel,
}: {
  accountId: string;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [symbol, setSymbol] = useState("");
  const [quantity, setQuantity] = useState("");
  const today = useLedgerToday();
  const [asOf, setAsOf] = useState(""); // empty means "today"
  const [costBasis, setCostBasis] = useState("");
  // The symbol's type (#1211). Until one is chosen the form follows the
  // symbol's stored type, and a create that matches it sends no `kind`.
  const settings = useQuery(symbolSettingsQuery);
  const [chosenKind, setChosenKind] = useState<Kind | null>(null);
  const stored = storedKind(symbol, settings.data);
  const kind = chosenKind ?? stored;
  const [error, setError] = useState<string | null>(null);
  const create = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/accounts/{account_id}/positions", {
        params: { path: { account_id: accountId } },
        body: {
          symbol: symbol.trim(),
          quantity: quantity.trim(),
          as_of: asOf || today,
          ...(costBasis.trim() ? { cost_basis: costBasis.trim() } : {}),
          ...(kind !== stored ? { kind } : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => setError(e.message),
  });

  return (
    <div className="mb-4 space-y-2 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-end gap-2">
        <Input
          aria-label="Symbol"
          className="w-28"
          placeholder="Symbol"
          value={symbol}
          onChange={(e) => setSymbol(e.target.value)}
        />
        <select
          aria-label="Type"
          className="h-9 rounded-md border border-border bg-card px-2 text-sm"
          value={kind}
          onChange={(e) => setChosenKind(e.target.value as Kind)}
        >
          {KINDS.map((k) => (
            <option key={k.value} value={k.value}>
              {k.label}
            </option>
          ))}
        </select>
        <Input
          aria-label="Quantity"
          className="w-36"
          placeholder="Quantity"
          value={quantity}
          onChange={(e) => setQuantity(e.target.value)}
        />
        <Input
          aria-label="As of"
          type="date"
          className="w-40"
          max={today}
          value={asOf || today}
          onChange={(e) => setAsOf(e.target.value)}
        />
        <Input
          aria-label="Cost basis (total, optional)"
          className="w-40"
          placeholder="Cost basis (optional)"
          value={costBasis}
          onChange={(e) => setCostBasis(e.target.value)}
        />
        <Button
          size="sm"
          disabled={create.isPending || !symbol.trim() || !quantity.trim()}
          onClick={() => create.mutate()}
        >
          Add
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      {stored === "crypto" && (
        <p className="text-xs text-muted-foreground">
          {kind === "crypto"
            ? `${symbolKey(symbol)} is already crypto, priced from Coinbase.`
            : `${symbolKey(symbol)} is crypto: adding it as a stock or fund makes it one for every account that holds it.`}
        </p>
      )}
      <ErrorText>{error}</ErrorText>
    </div>
  );
}
