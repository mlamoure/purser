/* What a person does with a late bill or an unmatched entry where Needs
 * attention lists it (#1188, decision 231): find the bank transaction that
 * paid it and link it, say what was paid on an account no bank feeds, move
 * its date, skip or cancel it, or be reminded tomorrow. One implementation
 * for both layouts (the Needs attention page's list and the Overview card's
 * small cards): `useBillActions` holds which panel is open and what to tell
 * the person, `BillButtons` draws a row's two buttons and its More menu,
 * `BillPanel` the open panel and `BillNotices` what happened.
 *
 * Every action is one call of /expected/{id}/... A row that is no longer
 * open answers 409 with what settled it: nothing was changed, so the panel
 * closes, the lists are read again and a notice says what settled it. The
 * server owns every rule (which rows may be linked, what a date change
 * moves); this file only shows and sends. */

import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { ATTENTION_KEY } from "../lib/attention";
import { addDays, formatDate } from "../lib/dates";
import { formatMoney, negateMoney, sumMoney } from "../lib/money";
import BankTextOffer, { type BankTextAnswer } from "./BankTextOffer";
import { Menu, MenuContent, MenuItem, MenuTrigger } from "./Menu";
import { Button, buttonVariants, ErrorText, Input, Label } from "./ui";

export type Bill = components["schemas"]["UnmatchedOut"];
type Expected = components["schemas"]["ExpectedOut"];
type Candidates = components["schemas"]["CandidatesOut"];
type Candidate = components["schemas"]["CandidateOut"];
type Resolution = components["schemas"]["ResolutionOut"];
type Flow = NonNullable<Bill["flow"]>;

/** The panels a row can open; Remind me tomorrow has none. */
export type PanelKind = "find" | "settle" | "date" | "skip";

/* The actions' words, each written out whole: they are the labels the
 * server's needs_attention actions carry (purser/attention.py), and a
 * backend test reads them here, as `label` entries, to keep the two the same. */
const FIND: Record<Flow, { label: string }> = {
  payment: { label: "Find payment" },
  income: { label: "Find deposit" },
  transfer: { label: "Find transfer" },
};
const FIND_TRANSACTION = { label: "Find transaction" };
const SETTLE: Record<Flow, { label: string }> = {
  payment: { label: "Mark paid" },
  income: { label: "Mark received" },
  transfer: { label: "Record transfer" },
};
const CHANGE_DATE = { label: "Change expected date" };
const SKIP = { label: "Skip this payment" };
const CANCEL = { label: "Cancel planned payment" };
const REMIND = { label: "Remind me tomorrow" };
const LINK: Record<Flow, string> = {
  payment: "Link this payment",
  income: "Link this deposit",
  transfer: "Link this transfer",
};

const flowOf = (b: Bill): Flow => b.flow ?? "payment";

/** An occurrence of a repeating schedule: it can be skipped and its
 * schedule edited. Every other row is a one-time payment, cancelled. */
const isRecurring = (b: Bill) => !!b.schedule_id && !b.one_time;

/** A row's name: its description, else its payee. */
export const billName = (b: Bill, entry = false) =>
  b.description || b.payee || (entry ? "Entry" : "Expected payment");

/** The register view that contains the row. `edit` opens its own edit form. */
export function billPath(b: Bill, { edit = false }: { edit?: boolean } = {}): string {
  const view = b.pending ? "pending" : b.hand_entry ? "unmatched" : "upcoming";
  return b.account_id
    ? `/accounts/${b.account_id}?status=${view}&start=${b.date}&end=${b.date}&transaction=${b.transaction_id}${edit ? "&edit=1" : ""}`
    : "/schedules";
}

/** The first button and the panel it opens. An account with a bank feed
 * waits for the bank's row, so the person finds it; with none nothing will
 * arrive, so they say what was paid. An unmatched entry is always on an
 * account with a feed (decision 461). */
function firstAction(b: Bill, entry: boolean): { panel: PanelKind; label: string } {
  if (entry) return { panel: "find", label: FIND_TRANSACTION.label };
  const flow = flowOf(b);
  if (b.connected === false) return { panel: "settle", label: SETTLE[flow].label };
  return { panel: "find", label: FIND[flow].label };
}

function panelLabel(b: Bill, panel: PanelKind, entry: boolean): string {
  if (panel === "find" || panel === "settle") return firstAction(b, entry).label;
  if (panel === "date") return CHANGE_DATE.label;
  return (isRecurring(b) ? SKIP : CANCEL).label;
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/* ------------------------------------------------------------- the calls */

/** The row is no longer open (409): nothing was changed. */
class SettledElsewhere extends Error {
  constructor(
    message: string,
    public resolution: Resolution,
  ) {
    super(message);
  }
}

function failure(error: unknown): Error {
  const detail = error && typeof error === "object" ? (error as { detail?: unknown }).detail : null;
  if (detail && typeof detail === "object" && (detail as { code?: unknown }).code === "expected_settled") {
    const settled = detail as components["schemas"]["SettledDetail"];
    return new SettledElsewhere(settled.message, settled.resolution);
  }
  return new Error(errorDetail(error));
}

const expectedQuery = (id: string) => ({
  queryKey: ["expected", id] as const,
  queryFn: async (): Promise<Expected> => {
    const { data, error } = await api.GET("/expected/{transaction_id}", {
      params: { path: { transaction_id: id } },
    });
    if (error) throw new Error(errorDetail(error));
    return data!;
  },
});

type Call =
  | { kind: "link"; bill: Bill; posted_id: string }
  | { kind: "settle"; bill: Bill; amount: string; date: string }
  | { kind: "reschedule"; bill: Bill; date: string }
  | { kind: "skip"; bill: Bill }
  | { kind: "remind"; bill: Bill };

async function send(call: Call) {
  const params = { path: { transaction_id: call.bill.transaction_id } };
  const res =
    call.kind === "link"
      ? await api.POST("/expected/{transaction_id}/link", { params, body: { posted_id: call.posted_id } })
      : call.kind === "settle"
        ? await api.POST("/expected/{transaction_id}/settle", {
            params,
            body: { amount: call.amount, date: call.date },
          })
        : call.kind === "reschedule"
          ? await api.POST("/expected/{transaction_id}/reschedule", { params, body: { date: call.date } })
          : call.kind === "skip"
            ? await api.POST("/expected/{transaction_id}/skip", { params })
            : await api.POST("/expected/{transaction_id}/remind", { params });
  if (res.error) throw failure(res.error);
  return res.data!;
}

/** Everything a settled, moved or skipped expected row can change. The
 * attention summary follows every successful write on its own
 * (useAttentionFollowsMutations); it is named here for a stale request,
 * which wrote nothing but learned the lists are out of date. */
const REFRESH = [
  "late-bills",
  "expected",
  "schedules",
  "schedule",
  "forecast",
  "register",
  "transaction",
  "transactions",
  "accounts",
  "account",
  "balance-chart",
  "proposed-matches",
  "suggestions",
  "auto-confirmed",
  "paid-candidates",
];

/* ------------------------------------------------------------ the wording */

const money = (value: string | null | undefined) => formatMoney(value ?? null);

/** What settled a row that was no longer open. */
export function settledText(name: string, found: Resolution | null): string {
  const tail = " Nothing was changed.";
  if (!found) return `${name} changed since this page loaded.${tail}`;
  switch (found.kind) {
    case "matched": {
      const what = found.payee || found.description || "a bank transaction";
      const facts = [found.amount != null ? money(found.amount) : null, found.date ? formatDate(found.date) : null]
        .filter(Boolean)
        .join(", ");
      return `${name} was already matched to ${what}${facts ? ` (${facts})` : ""}${found.auto ? " automatically" : ""}.${tail}`;
    }
    case "posted": {
      const facts = [found.amount != null ? money(found.amount) : null, found.date ? `on ${formatDate(found.date)}` : null]
        .filter(Boolean)
        .join(" ");
      return `${name} was already recorded as paid${facts ? `: ${facts}` : ""}.${tail}`;
    }
    case "skipped":
      return `${name} was already skipped.${tail}`;
    case "cancelled":
      return `${name} was already cancelled.${tail}`;
    case "removed":
      return `${name}: its schedule changed and no longer plans it.${tail}`;
    default:
      return `${name} changed since this page loaded.${tail}`;
  }
}

function doneText(call: Call, name: string, out: components["schemas"]["ActionOut"]): string {
  switch (call.kind) {
    case "link":
      return `${name} is linked to its bank transaction.`;
    case "settle":
      return `${name} is recorded: ${money(call.amount)} on ${formatDate(call.date)}.`;
    case "reschedule":
      return `${name} is now expected ${formatDate(call.date)}.`;
    case "skip":
      return isRecurring(call.bill) ? `${name} is skipped.` : `${name} is cancelled.`;
    case "remind":
      return `You will see ${name} again tomorrow (${formatDate(out.remind_on)}).`;
  }
}

/** "2 days later", "3 days earlier", "same day": the bank date against the
 * expected one. */
export const daysApartText = (days: number) =>
  days === 0 ? "same day" : `${plural(Math.abs(days), "day", "days")} ${days > 0 ? "later" : "earlier"}`;

const isZeroAmount = (value: string) => /^[+-]?0*(\.0*)?$/.test(value.trim());

/** "same amount", or the signed difference (bank minus expected). */
export const amountDifferenceText = (difference: string) =>
  isZeroAmount(difference) ? "same amount" : `differs by ${formatMoney(difference, { signDisplay: "always" })}`;

/** "Bank transactions within 30 days of Nov 10, 2026". */
const reachText = (days: number, date: string) =>
  days === 0
    ? `Bank transactions dated ${formatDate(date)}`
    : `Bank transactions within ${plural(days, "day", "days")} of ${formatDate(date)}`;

/* --------------------------------------------------------------- the hook */

/** What happened, and for a link the bank text to offer the schedule `name`. */
export type Notice = {
  id: string;
  bill: Bill;
  text: string;
  name?: string;
  bankText?: BankTextAnswer;
  bankTextResolution?: string | null;
};

export type BillActions = ReturnType<typeof useBillActions>;

/** One list's actions: which panel is open, the call in flight, and what
 * happened. `entries`: the list holds unmatched entries, not bills. */
export function useBillActions(entries = false) {
  const qc = useQueryClient();
  const [active, setActive] = useState<{ id: string; panel: PanelKind } | null>(null);
  const [notices, setNotices] = useState<Notice[]>([]);
  // The control that opened the panel: Cancel hands focus back to it.
  const opener = useRef<{ id: string; element: HTMLElement | null } | null>(null);
  const noticesRef = useRef<HTMLDivElement>(null);
  // The open panel's region, so a menu that opened it can hand it focus
  // once the menu has closed (a menu holds focus while it is open).
  const panelRef = useRef<HTMLDivElement>(null);
  // Counted up when a notice should take focus (the row it is about may be
  // gone from the list, and focus with it).
  const [announced, setAnnounced] = useState(0);
  useEffect(() => {
    if (announced) noticesRef.current?.focus();
  }, [announced]);

  const refresh = () => {
    for (const key of REFRESH) void qc.invalidateQueries({ queryKey: [key] });
    void qc.invalidateQueries({ queryKey: ATTENTION_KEY });
  };
  const notify = (bill: Bill, text: string, bankText?: BankTextAnswer) => {
    const notice = { id: bill.transaction_id, bill, text, name: billName(bill, entries), bankText };
    setNotices((was) => [...was.filter((n) => n.id !== notice.id), notice]);
    setAnnounced((n) => n + 1);
  };

  const clearPanel = (id: string) => {
    setActive((was) => was?.id === id ? null : was);
    if (opener.current?.id === id) opener.current = null;
  };

  /** The row was settled by something else: say what, and read the lists
   * again. `complete`: `found` already carries the payee and amount (it came
   * from the row's own read, not from a 409, which leaves them out). */
  const stale = async (bill: Bill, found: Resolution | null, complete = false) => {
    clearPanel(bill.transaction_id);
    let resolution = found;
    if (!complete) {
      try {
        const detail = await qc.fetchQuery({ ...expectedQuery(bill.transaction_id), staleTime: 0 });
        if (detail.resolution) resolution = detail.resolution;
      } catch {
        // The 409's own words stand.
      }
    }
    notify(bill, settledText(billName(bill, entries), resolution));
    refresh();
  };

  const run = useMutation({
    mutationFn: send,
    onSuccess: (out, call) => {
      clearPanel(call.bill.transaction_id);
      notify(call.bill, doneText(call, billName(call.bill, entries), out), out.bank_text);
      refresh();
    },
    onError: (error, call) => {
      if (error instanceof SettledElsewhere) void stale(call.bill, error.resolution);
    },
  });

  return {
    entries,
    active,
    notices,
    noticesRef,
    panelRef,
    /** The call in flight, if any. */
    pending: run.isPending ? (run.variables ?? null) : null,
    /** A failed call's message, unless the row was settled elsewhere (that
     * is a notice, not an error). */
    error: run.error && !(run.error instanceof SettledElsewhere) ? run.error.message : null,
    open(bill: Bill, panel: PanelKind, from: HTMLElement | null) {
      run.reset();
      opener.current = { id: bill.transaction_id, element: from };
      setActive({ id: bill.transaction_id, panel });
    },
    close() {
      run.reset();
      setActive(null);
      const back = opener.current;
      opener.current = null;
      back?.element?.focus();
    },
    act: run.mutate,
    stale,
    resolveBankText(id: string, resolution: string | null) {
      setNotices((was) => was.map((n) => n.id === id ? { ...n, bankTextResolution: resolution } : n));
    },
    dismiss(id: string) {
      setNotices((was) => was.filter((n) => n.id !== id));
    },
  };
}

/* ----------------------------------------------------------- what happened */

/** What the list's actions did, and what turned out to be settled already:
 * above the list, so a notice outlives the row it is about. */
export function BillNotices({ actions }: { actions: BillActions }) {
  return (
    <div ref={actions.noticesRef} tabIndex={-1} className="space-y-2 rounded-md outline-none">
      {actions.notices.map((n) => (
        <div
          key={n.id}
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-sm"
        >
          <p role="status" className="min-w-0 break-words">
            {n.text}
          </p>
          <Button size="sm" variant="ghost" onClick={() => actions.dismiss(n.id)}>
            Dismiss
          </Button>
          <BankTextOffer answer={n.bankText} label={n.name ?? ""} />
        </div>
      ))}
    </div>
  );
}

/* -------------------------------------------------------------- the buttons */

/** A row's two buttons and, for a bill, its More menu. An entry's second
 * button is Edit entry, a link to the register's own form. */
export function BillButtons({ bill, actions, primary = false }: {
  bill: Bill; actions: BillActions; primary?: boolean;
}) {
  const entry = actions.entries;
  const name = billName(bill, entry);
  const first = firstAction(bill, entry);
  const recurring = isRecurring(bill);
  const moreButton = useRef<HTMLButtonElement>(null);
  // A menu item that opens a panel: as the menu closes, focus goes to the
  // panel, not back to the menu's button.
  const toPanel = useRef(false);
  const openOf = (panel: PanelKind) =>
    actions.active?.id === bill.transaction_id && actions.active.panel === panel;
  const busy = actions.pending?.bill.transaction_id === bill.transaction_id;
  const editPath = entry && bill.account_id ? billPath(bill, { edit: true }) : null;
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button
        size="sm"
        variant={primary ? "default" : "outline"}
        aria-label={`${first.label}: ${name}`}
        aria-expanded={openOf(first.panel)}
        onClick={(e) => actions.open(bill, first.panel, e.currentTarget)}
      >
        {first.label}
      </Button>
      {entry ? (
        editPath && (
          <Link
            className={buttonVariants({ variant: "outline", size: "sm" })}
            to={editPath}
            aria-label={`Edit entry: ${name}`}
          >
            Edit entry
          </Link>
        )
      ) : (
        <>
          <Button
            size="sm"
            variant="outline"
            aria-label={`${CHANGE_DATE.label}: ${name}`}
            aria-expanded={openOf("date")}
            onClick={(e) => actions.open(bill, "date", e.currentTarget)}
          >
            {CHANGE_DATE.label}
          </Button>
          <Menu>
            <MenuTrigger asChild>
              <Button ref={moreButton} size="sm" variant="ghost" aria-label={`More actions: ${name}`}>
                More
              </Button>
            </MenuTrigger>
            <MenuContent
              onCloseAutoFocus={(e) => {
                if (!toPanel.current) return;
                toPanel.current = false;
                e.preventDefault();
                actions.panelRef.current?.focus();
              }}
            >
              <MenuItem
                onSelect={() => {
                  toPanel.current = true;
                  actions.open(bill, "skip", moreButton.current);
                }}
              >
                {(recurring ? SKIP : CANCEL).label}
              </MenuItem>
              {recurring && (
                <MenuItem asChild>
                  <Link to={`/schedules?edit=${bill.schedule_id}`}>Edit schedule</Link>
                </MenuItem>
              )}
              <MenuItem disabled={busy} onSelect={() => actions.act({ kind: "remind", bill })}>
                {REMIND.label}
              </MenuItem>
            </MenuContent>
          </Menu>
        </>
      )}
    </div>
  );
}

/* ---------------------------------------------------------------- the panel */

/** The open panel of `bill`: a labelled region that takes focus when it
 * opens. It reads the row first: the ledger day the date choices count
 * from, the series' next date, a transfer's other account, and whether the
 * row is still open (when it is not, the panel closes and a notice says
 * what settled it). */
export function BillPanel({ bill, panel, actions }: { bill: Bill; panel: PanelKind; actions: BillActions }) {
  const entry = actions.entries;
  const name = billName(bill, entry);
  const region = actions.panelRef;
  useEffect(() => {
    region.current?.focus();
  }, [region]);
  const detail = useQuery({ ...expectedQuery(bill.transaction_id), staleTime: 0, gcTime: 0 });
  const { stale } = actions;
  const open = panel === "find" ? detail.data?.can_match : detail.data?.open;
  const settledElsewhere = detail.data && !open ? detail.data : null;
  const reported = useRef(false);
  useEffect(() => {
    if (!settledElsewhere || reported.current) return;
    reported.current = true;
    void stale(bill, settledElsewhere.resolution, true);
  }, [settledElsewhere, stale, bill]);

  const label = panelLabel(bill, panel, entry);
  return (
    <div
      ref={region}
      role="region"
      tabIndex={-1}
      aria-label={`${label}: ${name}`}
      className="w-full space-y-3 rounded-md border border-border bg-background p-3 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <p className="font-medium">
        {label}: {name}
      </p>
      {detail.data?.change_note && <p className="whitespace-pre-wrap break-words">{detail.data.change_note}</p>}
      {detail.isPending && (
        <p role="status" className="text-muted-foreground">
          Loading {name}…
        </p>
      )}
      {detail.error && (
        <div role="alert" className="space-y-2">
          <p className="text-destructive">{`Could not load ${name}: ${detail.error.message}`}</p>
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" disabled={detail.isFetching} onClick={() => void detail.refetch()}>
              Retry
            </Button>
            <Button size="sm" variant="ghost" onClick={actions.close}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {detail.data && detail.data.can_match && panel === "find" && (
        <FindPanel bill={bill} detail={detail.data} actions={actions} />
      )}
      {detail.data?.open && panel === "settle" && <SettlePanel bill={bill} detail={detail.data} actions={actions} />}
      {detail.data?.open && panel === "date" && <DatePanel bill={bill} detail={detail.data} actions={actions} />}
      {detail.data?.open && panel === "skip" && <SkipPanel bill={bill} detail={detail.data} actions={actions} />}
    </div>
  );
}

type PanelProps = { bill: Bill; detail: Expected; actions: BillActions };

const who = (c: { payee?: string | null; description?: string | null }) => c.payee || c.description || "—";

/** Find payment, deposit, transfer or transaction: the bank transactions
 * that could settle the row, best first as the server ranks them; picking
 * one opens a comparison, and only its own button links. */
function FindPanel({ bill, detail, actions }: PanelProps) {
  const entry = actions.entries;
  const [days, setDays] = useState<number | null>(null);
  const [picked, setPicked] = useState<Candidate | null>(null);
  const found = useQuery({
    queryKey: ["expected", bill.transaction_id, "candidates", days ?? "automatic"],
    staleTime: 0,
    gcTime: 0,
    placeholderData: keepPreviousData,
    queryFn: async (): Promise<Candidates> => {
      const res = await api.GET("/expected/{transaction_id}/candidates", {
        params: { path: { transaction_id: bill.transaction_id }, query: days === null ? {} : { days } },
      });
      if (res.error) throw failure(res.error);
      return res.data!;
    },
  });
  const { stale } = actions;
  const settled = found.error instanceof SettledElsewhere ? found.error : null;
  const reported = useRef(false);
  useEffect(() => {
    if (!settled || reported.current) return;
    reported.current = true;
    void stale(bill, settled.resolution);
  }, [settled, stale, bill]);

  const data = found.data;
  const linkLabel = entry ? "Link this transaction" : LINK[detail.flow];
  const pending = actions.pending?.kind === "link";

  if (picked) {
    // The bank can report either side of a transfer. Compare both amounts
    // from the selected account using its signed difference.
    const expectedAmount = sumMoney([picked.amount, negateMoney(picked.amount_difference)]);
    const expectedWho = detail.payee || detail.description || billName(bill, entry);
    return (
      <div className="space-y-3">
        <p className="text-muted-foreground">Compare the two before you link them.</p>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-muted-foreground">
                <td />
                <th scope="col" className="px-2 py-1 text-left font-medium">
                  Expected
                </th>
                <th scope="col" className="px-2 py-1 text-left font-medium">
                  Bank transaction
                </th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row" className="py-1 pr-2 text-left font-medium text-muted-foreground">
                  Payee
                </th>
                <td className="break-words px-2 py-1">{expectedWho}</td>
                <td className="break-words px-2 py-1">{who(picked)}</td>
              </tr>
              <tr>
                <th scope="row" className="py-1 pr-2 text-left font-medium text-muted-foreground">
                  Date
                </th>
                <td className="px-2 py-1">{formatDate(detail.date)}</td>
                <td className="px-2 py-1">
                  {formatDate(picked.date)} <span className="text-muted-foreground">({daysApartText(picked.days_apart)})</span>
                </td>
              </tr>
              <tr>
                <th scope="row" className="py-1 pr-2 text-left font-medium text-muted-foreground">
                  Amount
                </th>
                <td className="px-2 py-1">{formatMoney(expectedAmount, { currency: detail.currency })}</td>
                <td className="px-2 py-1">
                  {formatMoney(picked.amount, { currency: detail.currency })}{" "}
                  <span className="text-muted-foreground">({amountDifferenceText(picked.amount_difference)})</span>
                </td>
              </tr>
              {detail.flow === "transfer" && (
                <tr>
                  <th scope="row" className="py-1 pr-2 text-left font-medium text-muted-foreground">
                    Account
                  </th>
                  <td className="break-words px-2 py-1">
                    {[detail.account_name, detail.counterparty_name].filter(Boolean).join(" and ")}
                  </td>
                  <td className="break-words px-2 py-1">{picked.account_name}</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {!picked.in_automatic_window && (
          <p className="text-xs text-muted-foreground">
            This date is outside what Purser checks on its own, so it stays unlinked until you link it.
          </p>
        )}
        <ErrorText>{actions.error}</ErrorText>
        <div className="flex flex-wrap gap-2">
          <Button
            size="sm"
            disabled={pending}
            onClick={() =>
              actions.act(
                { kind: "link", bill, posted_id: picked.transaction_id },
                {
                  // The bank row was taken meanwhile (422): back to a fresh list.
                  onError: (e) => {
                    if (e instanceof SettledElsewhere) return;
                    setPicked(null);
                    void found.refetch();
                  },
                },
              )
            }
          >
            {linkLabel}
          </Button>
          <Button size="sm" variant="outline" disabled={pending} onClick={() => setPicked(null)}>
            Back to the list
          </Button>
          <Button size="sm" variant="ghost" disabled={pending} onClick={actions.close}>
            Cancel
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      {data && (
        <p className="text-muted-foreground">
          {reachText(data.days, detail.date)}
          {data.days === data.automatic_days ? ": the dates Purser checks on its own." : "."} Pick one to compare
          it with {entry ? "your entry" : "what was expected"}.
        </p>
      )}
      {found.isPending && (
        <p role="status" className="text-muted-foreground">
          Loading bank transactions…
        </p>
      )}
      {found.error && !settled && (
        <div role="alert" className="space-y-2">
          <p className="text-destructive">{`Could not load bank transactions: ${found.error.message}`}</p>
          <Button size="sm" variant="outline" disabled={found.isFetching} onClick={() => void found.refetch()}>
            Retry
          </Button>
        </div>
      )}
      <ErrorText>{actions.error}</ErrorText>
      {data && data.rows.length === 0 && (
        <p role="status">
          No bank transaction {data.days === 0 ? "dated" : `within ${plural(data.days, "day", "days")} of`}{" "}
          {formatDate(detail.date)} could be this one.
          {data.wider_days !== null && " Search more dates to look further."}
        </p>
      )}
      {data && data.rows.length > 0 && (
        <ul aria-label="Bank transactions" className="divide-y divide-border rounded-md border border-border">
          {data.rows.map((c) => (
            <li key={c.transaction_id}>
              <button
                type="button"
                className="flex w-full flex-wrap items-baseline gap-x-3 gap-y-1 px-3 py-2 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                onClick={() => setPicked(c)}
              >
                <span className="whitespace-nowrap">{formatDate(c.date)}</span>
                <span className="min-w-0 grow break-words font-medium">{who(c)}</span>
                <span className="whitespace-nowrap">{formatMoney(c.amount, { currency: detail.currency })}</span>
                <span className="w-full text-xs text-muted-foreground">
                  {[
                    detail.flow === "transfer" ? c.account_name : null,
                    daysApartText(c.days_apart),
                    amountDifferenceText(c.amount_difference),
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {data?.truncated && (
        <p className="text-xs text-muted-foreground">More transactions fit than are listed: the closest are shown.</p>
      )}
      <div className="flex flex-wrap gap-2">
        {data && data.wider_days !== null && (
          <Button
            size="sm"
            variant="outline"
            disabled={found.isFetching}
            onClick={() => setDays(data.wider_days)}
          >
            Search more dates
          </Button>
        )}
        <Button size="sm" variant="ghost" onClick={actions.close}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

/** A decimal string's magnitude as a person types it: "-80.0000" -> "80.00". */
function magnitude(value: string | null): string {
  if (!value) return "";
  const m = /^[+-]?(\d*)(?:\.(\d*))?$/.exec(value.trim());
  if (!m) return "";
  const int = (m[1] ?? "").replace(/^0+(?=\d)/, "") || "0";
  const frac = (m[2] ?? "").replace(/0+$/, "").padEnd(2, "0");
  return `${int}.${frac}`;
}

const AMOUNT = /^\d+(\.\d{1,4})?$/;

/** Mark paid, Mark received, Record transfer: the amount and date that were
 * actually paid, on an account no bank feeds. */
function SettlePanel({ bill, detail, actions }: PanelProps) {
  const id = useId();
  const [amount, setAmount] = useState(() => magnitude(detail.amount));
  const [date, setDate] = useState(detail.date);
  const [problem, setProblem] = useState<string | null>(null);
  const negative = (detail.amount ?? "").trim().startsWith("-");
  const label = SETTLE[detail.flow].label;
  const where =
    detail.flow === "transfer"
      ? `Records this transfer on both accounts${
          detail.account_name && detail.counterparty_name
            ? `, ${detail.account_name} and ${detail.counterparty_name}`
            : ""
        }, with the amount and date it actually had.`
      : detail.flow === "income"
        ? `Records this deposit${detail.account_name ? ` to ${detail.account_name}` : ""} as received, with the amount and date it actually had.`
        : `Records this payment${detail.account_name ? ` from ${detail.account_name}` : ""} as paid, with the amount and date it actually had.`;
  const pending = actions.pending?.kind === "settle";
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const typed = amount.trim();
    if (!AMOUNT.test(typed) || isZeroAmount(typed)) {
      setProblem("Enter the amount as a number, such as 84.25.");
      return;
    }
    if (!date) {
      setProblem("Choose the date it was paid.");
      return;
    }
    setProblem(null);
    actions.act({ kind: "settle", bill, amount: `${negative ? "-" : ""}${typed}`, date });
  };
  return (
    <form className="space-y-3" onSubmit={submit} noValidate>
      <p className="text-muted-foreground">
        {where} No bank feeds {detail.flow === "transfer" ? "these accounts" : "this account"}, so nothing will
        arrive to match it.
      </p>
      <div className="flex flex-wrap gap-3">
        <div className="flex flex-col gap-1">
          <Label htmlFor={`${id}-amount`}>
            {detail.flow === "income" ? "Amount received" : detail.flow === "transfer" ? "Amount moved" : "Amount paid"}
          </Label>
          <Input
            id={`${id}-amount`}
            className="w-36"
            inputMode="decimal"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
          />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={`${id}-date`}>Date</Label>
          <Input id={`${id}-date`} className="w-44" type="date" max={detail.ledger_today} value={date} onChange={(e) => setDate(e.target.value)} />
        </div>
      </div>
      <ErrorText>{problem ?? actions.error}</ErrorText>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" type="submit" disabled={pending}>
          {label}
        </Button>
        <Button size="sm" type="button" variant="ghost" disabled={pending} onClick={actions.close}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

/** Change expected date: today, tomorrow, in one week or a chosen day, each
 * counted from the ledger day the server names (never the browser's clock). */
function DatePanel({ bill, detail, actions }: PanelProps) {
  const id = useId();
  const today = detail.ledger_today;
  const choices = [
    { key: "today", name: "Today", date: today },
    { key: "tomorrow", name: "Tomorrow", date: addDays(today, 1) },
    { key: "week", name: "In one week", date: addDays(today, 7) },
  ];
  const [choice, setChoice] = useState("today");
  const [own, setOwn] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const pending = actions.pending?.kind === "reschedule";
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const date = choice === "own" ? own : choices.find((c) => c.key === choice)?.date;
    if (!date) {
      setProblem("Choose a date.");
      return;
    }
    setProblem(null);
    actions.act({ kind: "reschedule", bill, date });
  };
  return (
    <form className="space-y-3" onSubmit={submit} noValidate>
      <p className="text-muted-foreground">
        Expected {formatDate(detail.date)}. Changes this payment only.
        {detail.recurring && " The rest of the series keeps its dates."}
      </p>
      <fieldset className="space-y-2">
        <legend className="mb-1 text-sm font-medium">New expected date</legend>
        {choices.map((c) => (
          <label key={c.key} className="flex items-center gap-2">
            <input
              type="radio"
              name={`${id}-when`}
              checked={choice === c.key}
              onChange={() => setChoice(c.key)}
            />
            <span>
              {c.name} ({formatDate(c.date)})
            </span>
          </label>
        ))}
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-2">
            <input type="radio" name={`${id}-when`} checked={choice === "own"} onChange={() => setChoice("own")} />
            <span>Choose date</span>
          </label>
          {choice === "own" && (
            <Input
              className="w-44"
              type="date"
              aria-label="Date"
              min={today}
              value={own}
              onChange={(e) => setOwn(e.target.value)}
            />
          )}
        </div>
      </fieldset>
      <ErrorText>{problem ?? actions.error}</ErrorText>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" type="submit" disabled={pending}>
          Change date
        </Button>
        <Button size="sm" type="button" variant="ghost" disabled={pending} onClick={actions.close}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

/** Skip this payment (an occurrence of a series) or Cancel planned payment
 * (a one-time one): a confirmation that names what goes. */
function SkipPanel({ bill, detail, actions }: PanelProps) {
  const name = billName(bill, actions.entries);
  const recurring = detail.recurring;
  const what = `${name}, ${formatMoney(detail.amount, { currency: detail.currency })} expected ${formatDate(detail.date)}`;
  const pending = actions.pending?.kind === "skip";
  return (
    <div className="space-y-3">
      <p>
        {recurring ? `Skip ${what}?` : `Cancel ${what}?`}{" "}
        {recurring
          ? detail.next_date
            ? `The next one is expected ${formatDate(detail.next_date)}.`
            : ""
          : "It will not be expected again."}
      </p>
      <ErrorText>{actions.error}</ErrorText>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="destructive" disabled={pending} onClick={() => actions.act({ kind: "skip", bill })}>
          {(recurring ? SKIP : CANCEL).label}
        </Button>
        <Button size="sm" variant="outline" disabled={pending} onClick={actions.close}>
          Keep it
        </Button>
      </div>
    </div>
  );
}
