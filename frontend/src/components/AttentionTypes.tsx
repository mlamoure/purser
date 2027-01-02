/* What each Needs attention type shows (#750, decision 154), shared by the
 * Needs attention page and its Dashboard preview so both use the same
 * components and buttons. The summary (lib/attention.ts) says which types
 * there are, their words and counts and which suggestion kinds each holds;
 * the items come from the reads the Dashboard card always used
 * (/suggestions, /matching/unmatched, /matching/auto-confirmed and
 * /suggestions/attached-automatically, /transactions/review-summary, and
 * /merges for the split entries to merge, #1042). The only knowledge kept here is which
 * component draws which kind of item, as before. */

import { useContext, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Link } from "react-router-dom";
import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueries,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatMoney, moneySign } from "../lib/money";
import { accountNamesQuery, namesFrom } from "../lib/names";
import { formatDate, formatDueDate } from "../lib/dates";
import { ATTENTION_KEY, attentionPath, type AttentionType } from "../lib/attention";
import { cn } from "../lib/utils";
import { EstimatedAmount } from "./EstimatedAmount";
import { Hint } from "./Tooltip";
import { AttentionMore, AttentionRow, AttentionRows, insertRetainedRows, type RetainedAttentionRow } from "./AttentionRow";
import { MenuItem } from "./Menu";
import BankTextOffer from "./BankTextOffer";
import {
  confirmableInBulk,
  matchDifference,
  attentionMatchWords,
  type MatchOutcome,
  type MatchOffers,
  type MatchDraft,
  SuggestionCard,
  type SuggestionOut,
} from "./SuggestionCard";
import CompetingMatches, { type MatchChoices } from "./CompetingMatches";
import { Badge, Button, buttonVariants, Card, ErrorText, Input } from "./ui";
import { attentionCardId, holdingsTabPath, linkedCardClass, useScrollToCard } from "./attentionLink";
import { type Bill, BillButtons, billName, BillNotices, BillPanel, billPath, useBillActions } from "./LateBillActions";
import { inventoryQuery } from "../pages/settings/FeedStatus";
import { type Rule, rulesQuery } from "../pages/settings/Rules";
import { type SplitEntries } from "./register/Merge";
import { portfolioQuery } from "./HoldingsTable";
import { useLedgerToday } from "../lib/clock";

type ReviewSummary = components["schemas"]["ReviewSummary"];
type ReviewAccount = components["schemas"]["ReviewAccountSummary"];
type RuleConfirmed = components["schemas"]["RuleConfirmedOut"];
type AttachedAutomatically = components["schemas"]["AttachedAutomaticallyOut"];
/** One row of Done for you: a scheduled payment a schedule's rule confirmed
 * (#705), or a bank row attached to the split line it was the other side
 * of (#627, decision 180). One list, newest first, one Undo per row. */
export type DoneRow =
  | { kind: "rule"; at: string; row: RuleConfirmed }
  | { kind: "split_backing"; at: string; row: AttachedAutomatically };
// transfer_link cards are history only: no page lists them.
type Kind = Exclude<SuggestionOut["kind"], "transfer_link">;
export type Sort = "oldest" | "confidence" | "difference";

/** The suggestion kinds SuggestionCard draws. A kind outside it (one a newer
 * server adds) still shows its type, title, help and count. */
const CARD_KINDS: readonly string[] = [
  "match",
  "transfer_pair",
  "split",
  "schedule",
  "schedule_update",
  "trade_rule",
  "sign_change",
  "split_backing",
] satisfies Kind[];

/** How a type's items are drawn: per-account review links, the late-bills
 * list, the auto-confirmed list, or suggestion cards. Decided by what the
 * type holds (the summary's `kinds`), plus the keys of the types that are
 * not suggestions, whose components predate #750. */
export function bodyOf(type: AttentionType):
  | "late_bills"
  | "unmatched_entries"
  | "late_transfers"
  | "auto_confirmed"
  | "uncategorized"
  | "reconciliation_adjustments"
  | "bank_connections"
  | "rules_to_closed_accounts"
  | "split_entries"
  | "uncategorized_other"
  | "stale_prices"
  | "suggestions"
  | "none" {
  switch (type.key) {
    case "late_bills":
      return "late_bills";
    case "confirmed_automatically":
      return "auto_confirmed";
    case "unmatched_entries":
    case "late_transfers":
    case "uncategorized":
    case "reconciliation_adjustments":
    case "bank_connections":
    case "rules_to_closed_accounts":
    case "split_entries":
    case "uncategorized_other":
    case "stale_prices":
      return type.key;
  }
  return type.kinds.some((k) => CARD_KINDS.includes(k.kind)) ? "suggestions" : "none";
}

/* ---------------------------------------------------------------- reads */

/** The unmatched report's expected rows: one read for the two types made
 * from it. `attention` is the server's rule (#1188, decision 231): which
 * type lists a late row today, none while a proposal holds it or it waits
 * for "Remind me tomorrow". */
function useExpectedRows(attention: NonNullable<Bill["attention"]>) {
  return useQuery({
    queryKey: ["late-bills"],
    queryFn: async () => {
      const { data, error } = await api.GET("/matching/unmatched", {
        params: { query: { direction: "expected" } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
    select: (rows) => rows.filter((b) => b.attention === attention),
  });
}

/** Planned payments, deposits and transfers past their date with nothing
 * recorded for them yet. */
export const useLateBills = () => useExpectedRows("late_bill");

/** Entries recorded after the fact that no bank transaction has matched. */
export const useUnmatchedEntries = () => useExpectedRows("unmatched_entry");

/** Rows that need review, per account. */
export function useReviewSummary(account = "") {
  return useQuery({
    queryKey: ["needs-review", "summary", ...(account ? [account] : [])],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/review-summary", { params: { query: account ? { account } : {} } });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
  });
}

/** What was done automatically in the last 7 days: what schedules' rules
 * confirmed and the bank rows attached to a split line, newest first. */
export function useAutoConfirmed(account: string, enabled = true) {
  return useQuery({
    queryKey: ["auto-confirmed", account],
    enabled,
    placeholderData: keepPreviousData,
    queryFn: async (): Promise<DoneRow[]> => {
      const query = { ...(account ? { account } : {}) };
      const [rules, attached] = await Promise.all([
        api.GET("/matching/auto-confirmed", { params: { query } }),
        api.GET("/suggestions/attached-automatically", { params: { query } }),
      ]);
      if (rules.error) throw new Error(errorDetail(rules.error));
      if (attached.error) throw new Error(errorDetail(attached.error));
      const rows: DoneRow[] = [
        ...(rules.data ?? []).map((row) => ({ kind: "rule" as const, at: row.decided_at, row })),
        ...(attached.data ?? []).map((row) => ({
          kind: "split_backing" as const,
          at: row.decided_at,
          row,
        })),
      ];
      return rows.sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0));
    },
  });
}

/* ------------------------------------------------------------ headings */

/** A type's heading: title, count and help line. A problem carries the
 * warning marker, with its level title for a screen reader (never colour
 * alone); a quiet type (recommended, done) reads lighter. */
export function TypeHeading({
  type,
  levelTitle,
  as: H = "h3",
  quiet = false,
  children,
}: {
  type: AttentionType;
  /** The level's title from the summary ("Problems"), read before a problem's title. */
  levelTitle?: string;
  as?: "h2" | "h3";
  quiet?: boolean;
  /** Extra things on the heading's line (a link). */
  children?: React.ReactNode;
}) {
  const problem = type.level === "problem";
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        {problem && <ProblemMarker />}
        <H className={cn("text-base", quiet ? "font-medium text-muted-foreground" : "font-semibold")}>
          {problem && levelTitle && <span className="sr-only">{levelTitle}:</span>}
          {problem && levelTitle && " "}
          {type.title}
        </H>
        <Badge variant={problem ? "amber" : "default"}>{type.count}</Badge>
        {children}
      </div>
      <p className="mt-1 text-xs text-muted-foreground">{type.help}</p>
    </div>
  );
}

/** The warning dot of a problem type; `label` is its spoken equivalent. */
export function ProblemMarker({ label }: { label?: string }) {
  return (
    <>
      <span aria-hidden="true" className="inline-block h-2 w-2 shrink-0 rounded-full bg-warning" />
      {label && <span className="sr-only">{label}:</span>}
      {label && " "}
    </>
  );
}

/* --------------------------------------------------------------- bodies */

/** A type's own read: loading, or its error with a retry, until it answers;
 * then its items. Never an empty list under a count while it loads. */
export function BodyState<T>({
  query,
  what,
  children,
}: {
  query: Pick<UseQueryResult<T>, "data" | "error" | "isPending" | "refetch" | "isFetching">;
  what: string;
  children: (data: T) => React.ReactNode;
}) {
  if (query.data !== undefined) return <>{children(query.data)}</>;
  if (query.error)
    return (
      <div role="alert" className="space-y-2 text-sm">
        <p className="text-destructive">{`Could not load ${what}: ${query.error.message}`}</p>
        <Button size="sm" variant="outline" disabled={query.isFetching} onClick={() => void query.refetch()}>
          Retry
        </Button>
      </div>
    );
  return (
    <p role="status" className="text-sm text-muted-foreground">
      Loading {what}…
    </p>
  );
}

const daysAgo = (n: number) => `${n} ${n === 1 ? "day" : "days"} ago`;

/** A late bill's amount (an estimate reads as one), date and lateness.
 * `unbroken`: each part stays on one line, so a narrow card breaks the line
 * only between them ("12 / days ago" never splits). */
function LateBillFacts({
  bill: b,
  unbroken = false,
  entry = false,
}: {
  bill: Bill;
  unbroken?: boolean;
  /** An unmatched entry happened on its date; a bill was expected then. */
  entry?: boolean;
}) {
  const amount = b.amount_estimated ? <EstimatedAmount value={b.amount} source={b.amount_source} /> : formatMoney(b.amount);
  const when = `${entry ? "dated" : "expected"} ${formatDueDate(b.date, b.date_estimated)}`;
  if (unbroken)
    return (
      <>
        <span className="whitespace-nowrap font-semibold tabular-nums text-foreground">{amount}</span> ·{" "}
        <span className="whitespace-nowrap">{when}</span> ·{" "}
        <span className="whitespace-nowrap">{daysAgo(b.aging_days)}</span>
      </>
    );
  return (
    <>
      <span className="font-semibold tabular-nums text-foreground">{amount}</span> · {when} · {daysAgo(b.aging_days)}
    </>
  );
}

/** A late bill's paused-schedule label. */
function LateBillBadges({ bill: b }: { bill: Bill }) {
  return b.schedule_status === "paused" ? <Badge>Scheduled transaction paused</Badge> : null;
}

const nameLink = "font-medium text-foreground underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-sm";

/** Late bills, or with `entries` unmatched entries (#1188, decision 231):
 * each row's name opens its entry in the register, and its actions are
 * here: find the payment (or say what was paid where no bank feeds the
 * account), change its date, and More; an entry has Find transaction and
 * Edit entry. The open action's panel sits under its row. What an action
 * did, and what turned out to be settled already, is said above the list,
 * so it outlives the row. `empty` is shown when no row is left. */
export function LateBillsList({
  bills,
  focus,
  entries = false,
  empty = null,
}: {
  bills: Bill[];
  focus: string | null;
  entries?: boolean;
  empty?: React.ReactNode;
}) {
  useScrollToCard(focus, bills.some((b) => b.transaction_id === focus));
  const actions = useBillActions(entries);
  const accounts = useQuery(accountNamesQuery);
  const selection = useContext(AttentionRows);
  useEffect(() => {
    if (actions.active) selection?.setOpen(actions.active.id);
  }, [actions.active]);
  const resolved = actions.notices.filter((n) => !bills.some((b) => b.transaction_id === n.id));
  // Both types list past dates oldest first, with the transaction ID breaking ties.
  const shown = resolved.length ? [...bills, ...resolved.map((n) => n.bill)].sort(
    (a, b) => a.date.localeCompare(b.date) || a.transaction_id.localeCompare(b.transaction_id),
  ) : bills;
  return shown.length ? shown.map((bill) => {
    const id = bill.transaction_id;
    const name = billName(bill, entries);
    const currency = accounts.data?.find((account) => account.id === bill.account_id)?.currency;
    const notice = actions.notices.find((n) => n.id === id);
    const hasOffer = Boolean(notice?.bankText?.offer);
    const resolution = notice?.bankTextResolution;
    return (
      <AttentionRow key={id} id={id}
        name={<>{name} <LateBillBadges bill={bill} /></>}
        why={`${bill.account_name ?? ""} · ${entries ? `dated ${daysAgo(bill.aging_days)}` : plural(bill.aging_days, "day late", "days late")}`}
        date={bill.date} dateEstimated={bill.date_estimated} negative={moneySign(bill.amount) < 0}
        amount={bill.amount_estimated ? <EstimatedAmount value={bill.amount} source={bill.amount_source} currency={currency} /> : formatMoney(bill.amount, { currency })}
        result={notice && <div role="status" tabIndex={-1}
          ref={actions.notices.at(-1)?.id === id && (!selection?.open || selection.open === id) ? actions.noticesRef : undefined}>
          {notice.text}
        </div>}
        questionWaiting={hasOffer && resolution === undefined}
        actions={notice ? <Button size="sm" variant="ghost" onClick={() => actions.dismiss(id)}>Dismiss</Button>
          : <BillButtons bill={bill} actions={actions} primary />}
        details={notice ? (hasOffer && resolution !== null ? (
          <BankTextOffer answer={notice.bankText} label={name} resolution={resolution}
            onResolved={(answer) => {
              actions.resolveBankText(id, answer);
              if (answer === null && selection?.open === id) selection.setOpen(null);
            }} />
        ) : undefined) : <>
          {actions.active?.id === id
            ? <BillPanel key={actions.active.panel} bill={bill} panel={actions.active.panel} actions={actions} />
            : <Link className={nameLink} to={billPath(bill)}>Open in register</Link>}
        </>}
      />
    );
  }) : empty;
}

/** What was done automatically this week: each scheduled payment
 * matched on its own at another amount (#705, decisions 142 and 456), with its
 * difference and Send to review, and each bank row attached to the split
 * line it was the other side of (#627, decision 180), with Undo. */
export function AutoConfirmedList({ rows, focus }: { rows: DoneRow[]; focus: string | null }) {
  const accounts = useQuery(accountNamesQuery);
  const [retained, setRetained] = useState<Map<string, RetainedAttentionRow<DoneRow>>>(() => new Map());
  const [returned, setReturned] = useState(new Set<string>());
  const [undone, setUndone] = useState(new Set<string>());
  const idOf = (r: DoneRow) => (r.kind === "rule" ? r.row.match_id : r.row.suggestion_id);
  const shown = insertRetainedRows(rows, retained.values(), idOf);
  useScrollToCard(focus, shown.some((row) => idOf(row) === focus));
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const refresh = () => {
    setError(null);
    for (const key of [
      "auto-confirmed",
      "suggestions",
      "late-bills",
      "schedules",
      "register",
      "transaction",
      "accounts",
    ])
      qc.invalidateQueries({ queryKey: [key] });
  };
  const review = useMutation({
    mutationFn: async ({ row }: RetainedAttentionRow<DoneRow>) => {
      const { error: err } = await api.POST("/matching/{match_id}/review", {
        params: { path: { match_id: idOf(row) } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: (_, item) => {
      const id = idOf(item.row);
      setRetained((old) => new Map(old).set(id, item));
      setReturned((old) => new Set(old).add(id));
      refresh();
    },
    onError: (e: Error) => setError(e.message),
  });
  const undo = useMutation({
    mutationFn: async ({ row }: RetainedAttentionRow<DoneRow>) => {
      const { error: err } = await api.POST("/suggestions/{suggestion_id}/undo", {
        params: { path: { suggestion_id: idOf(row) } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: (_, item) => {
      const id = idOf(item.row);
      setRetained((old) => new Map(old).set(id, item));
      setUndone((old) => new Set(old).add(id));
      refresh();
    },
    onError: (e: Error) => setError(e.message),
  });
  return (
    <>
      {shown.map((item, position) => {
        const id = idOf(item);
        const row = item.row;
        const currency = accounts.data?.find((account) => account.id === row.account_id)?.currency;
        const done = item.kind === "rule" ? returned.has(id) : undone.has(id);
        const why = item.kind === "rule" ? attentionMatchWords(item.row.attention_difference, currency,
          matchDifference({
            expected_id: "", posted_id: id, account: "", label: row.label,
            expected_date: item.row.expected_date, expected_amount: item.row.expected_amount,
            posted_date: row.posted_date, posted_amount: row.posted_amount, variance: item.row.variance,
          }, currency).text) : `matched to the split of ${formatDate(item.row.split_date)}`;
        return (
          <AttentionRow key={id} id={id} name={row.label} why={`${row.account_name} · ${why}`}
            date={row.posted_date} negative={moneySign(row.posted_amount) < 0} amount={formatMoney(row.posted_amount, { currency })}
            result={done ? <span role="status">{item.kind === "rule" ? "Sent to review" : "Match undone"}</span> : undefined}
            actions={done ? undefined : item.kind === "rule"
              ? <Button size="sm" variant="outline" disabled={review.isPending} onClick={() => review.mutate({ row: item, position })}>Send to review</Button>
              : <Hint text="The bank transaction comes back as it was and is never matched to this split entry again automatically">
                  <Button size="sm" variant="outline" disabled={undo.isPending} onClick={() => undo.mutate({ row: item, position })}>Undo</Button>
                </Hint>}
            details={item.kind === "rule" && item.row.posted_description
              ? <p>{item.row.posted_description}</p> : undefined}
          />
        );
      })}
      {error && <ErrorText>{error}</ErrorText>}
    </>
  );
}

/** The two review reasons a type lists per account. */
type ReviewKey = "uncategorized" | "reconciliation_adjustments";

/** The accounts a review type has rows in, each with its count in words
 * and a link that opens the account's register filtered the way the card's
 * links always did. The register cannot narrow to one reason, so the link
 * promises no number. */
export function reviewAccounts(
  summary: ReviewSummary | undefined,
  key: ReviewKey,
  account: string,
): { account: ReviewAccount; count: number }[] {
  return (summary?.accounts ?? [])
    .filter((a) => !account || a.account_id === account)
    .map((a) => ({ account: a, count: a[key] }))
    .filter((a) => a.count > 0);
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** One account's count, in words, for a review type. */
function reviewCount(key: ReviewKey, n: number) {
  if (key === "uncategorized") return `${n} with no category`;
  return plural(n, "reconciliation adjustment", "reconciliation adjustments");
}

/** Where a review type's Open in register goes: the account's register
 * filtered to the rows that need review. */
const registerPath = (accountId: string) => `/accounts/${accountId}?needs_review=true`;

export function ReviewAccountLinks({
  rows,
  type,
}: {
  rows: { account: ReviewAccount; count: number }[];
  type: ReviewKey;
}) {
  return rows.map(({ account: a, count }) => (
    <AttentionRow key={a.account_id} id={a.account_id} name={a.name} why={reviewCount(type, count)}
      actions={<Link className={buttonLink} aria-label={`Open in register: ${a.name}`} to={registerPath(a.account_id)}>Open in register</Link>}
    />
  ));
}

/** Where Other uncategorized transactions' link goes: the Transactions page
 * searched to those rows (the summary's `q`), on `account` when one is
 * chosen. */
export function uncategorizedOtherPath(q: string, account: string): string {
  return `/transactions?${new URLSearchParams({ q, ...(account ? { account } : {}) })}`;
}

/** Other uncategorized transactions (#796): how many and from when, a
 * link to them, and the recommendation's two buttons. One recommendation,
 * whatever the number. The summary's count covers every account, so with
 * an account chosen only the link, narrowed to it, is shown. Snooze 30d and
 * Don't show this again hide the recommendation only (the count stays on
 * GET /transactions/review-summary); the answer replaces the buttons with
 * what was done and an Undo, the web's one way to show it again. */
export function UncategorizedOther({
  other,
  account,
  scoped,
}: {
  other: ReviewSummary["uncategorized_other"];
  account: string;
  scoped: boolean;
}) {
  // What the last button did: the page keeps a section it has shown, and its
  // body reads review-summary, whose count stays, so the answer is said here.
  const [done, setDone] = useState<components["schemas"]["DismissOut"] | null>(null);
  const dismiss = useMutation({
    mutationFn: async (decision: "snooze" | "never" | "restore") => {
      const { data, error } = await api.POST("/attention/dismiss", {
        body: { kind: "uncategorized_other", decision },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    onSuccess: (out) => setDone(out.hidden ? out : null),
  });
  return (
    <>
      <AttentionRow id="uncategorized_other"
        name={scoped ? plural(other.count, "transaction", "transactions") : "Uncategorized transactions"}
        why={scoped && other.oldest_date && other.newest_date ? `${formatDate(other.oldest_date)}–${formatDate(other.newest_date)}` : undefined}
        result={done && <span role="status">{done.until ? `Snoozed until ${formatDate(done.until)}.` : "Hidden. It won't show here again."}</span>}
        actions={done ? (
          <Button type="button" variant="outline" size="sm" disabled={dismiss.isPending}
            onClick={() => dismiss.mutate("restore")}>Undo</Button>
        ) : <>
          <Link className={buttonLink} to={uncategorizedOtherPath(other.q, account)}>Show them</Link>
          <Button type="button" variant="outline" size="sm" disabled={dismiss.isPending}
            onClick={() => dismiss.mutate("snooze")}>Snooze 30d</Button>
          <AttentionMore name="Other uncategorized transactions">
            <MenuItem disabled={dismiss.isPending} onSelect={() => dismiss.mutate("never")}>Don't show this again</MenuItem>
          </AttentionMore>
        </>}
      />
      {dismiss.error && <ErrorText>{dismiss.error.message}</ErrorText>}
    </>
  );
}

/** What Dismiss all says on the two Recommendations types of suggestion
 * cards (#1192, decision 235), the only types the server dismisses whole. */
const DISMISS_ALL: Record<string, { one: string; many: string; yoursOne: string; yoursMany: string }> = {
  recommended_schedules: {
    one: "recommended scheduled transaction",
    many: "recommended scheduled transactions",
    yoursOne: "you can still add it yourself",
    yoursMany: "you can still add any of them yourself",
  },
  category_rules: {
    one: "category rule recommendation",
    many: "category rule recommendations",
    yoursOne: "you can still create that rule yourself",
    yoursMany: "you can still create any of those rules yourself",
  },
};

/** The question Dismiss all asks: the count and what it means, in the type's words. */
export function dismissAllPrompt(key: string, n: number): string | null {
  const words = DISMISS_ALL[key];
  if (!words) return null;
  return n === 1
    ? `Dismiss 1 ${words.one}? Purser won't suggest it again; ${words.yoursOne}.`
    : `Dismiss all ${n} ${words.many}? Purser won't suggest them again; ${words.yoursMany}.`;
}

/** Dismiss all on a Recommendations type of suggestion cards (#1192): one
 * confirmation that names the count shown (with the page's account), then
 * every open card of the type is rejected for good, as Reject this one
 * rejects each; snoozed cards stay. The count goes with the call, so a card
 * filed since the page read it is refused rather than dismissed unseen. */
export function DismissAll({ type, account }: { type: AttentionType; account: string }) {
  const qc = useQueryClient();
  const [dismissed, setDismissed] = useState<number | null>(null);
  const dismiss = useMutation({
    mutationFn: async (count: number) => {
      const { data, error, response } = await api.POST("/attention/dismiss", {
        body: {
          kind: type.key as "recommended_schedules" | "category_rules",
          decision: "reject",
          confirm_count: count,
          ...(account ? { account } : {}),
        },
      });
      // Refused because the count changed since the page read it: a card
      // was filed or decided meanwhile. Said for a person, not the API's
      // "re-send with confirm_count" words.
      if (error && response.status === 422 && errorDetail(error).includes("confirm_count="))
        throw new Error("The list changed since this page loaded. Check it and dismiss again.");
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    onSuccess: (out) => setDismissed(out.dismissed ?? 0),
    // Either way the count and the cards are read again, so a refused click
    // leaves the heading with the count the next try confirms.
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: ["suggestions"] });
      void qc.invalidateQueries({ queryKey: ATTENTION_KEY });
    },
  });
  const prompt = dismissAllPrompt(type.key, type.count);
  if (!prompt) return null;
  return (
    <>
      {type.count > 0 && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={dismiss.isPending}
          onClick={() => {
            if (window.confirm(prompt)) dismiss.mutate(type.count);
          }}
        >
          Dismiss all
        </Button>
      )}
      {dismissed !== null && type.count === 0 && (
        <span role="status" className="text-sm text-muted-foreground">
          {`Dismissed ${dismissed}.`}
        </span>
      )}
      {dismiss.error && <ErrorText>{dismiss.error.message}</ErrorText>}
    </>
  );
}

/** Uncategorized transactions' two numbers: those inside the window, which
 * count toward the total, and every one. */
export function UncategorizedCounts({ type, days }: { type: AttentionType; days: number }) {
  return (
    <p className="text-sm">
      <span className="font-medium">{type.counted}</span> in the last {days} days ·{" "}
      <span className="font-medium">{type.count}</span> in all
    </p>
  );
}

/** One kind's suggestion cards, a page at a time (or the first `limit` in a
 * preview). A linked card loads pages until it is shown, then scrolls into
 * view (#719). */
function KindCards({
  kind,
  total,
  account,
  sort,
  focus,
  limit,
  rowType,
}: {
  kind: Kind;
  total: number;
  account: string;
  sort: Sort;
  focus: string | null;
  /** A preview: only this many cards, no paging. */
  limit?: number;
  rowType?: string;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const [heading, setHeading] = useState<HTMLElement | null>(null);
  useEffect(() => {
    if (rowType) setHeading(document.getElementById(`attention-actions-${rowType}`));
  }, [rowType]);
  const size = limit ?? 10;
  const pages = useInfiniteQuery({
    queryKey: ["suggestions", kind, account, sort, size, rowType ?? null],
    initialPageParam: 0,
    placeholderData: keepPreviousData,
    queryFn: async ({ pageParam }) => {
      const { data, error } = await api.GET("/suggestions", {
        params: {
          query: {
            kind,
            limit: size,
            offset: pageParam,
            sort,
            ...(rowType ? { attention: true } : {}),
            ...(account ? { account } : {}),
          },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
    getNextPageParam: (last, all) => {
      if (limit) return undefined;
      const loaded = all.reduce((n, page) => n + page.length, 0);
      return last.length === size && loaded < total ? loaded : undefined;
    },
  });
  // A match card someone just decided leaves the server's list at once; it
  // stays here, decided, so its Undo is still in reach (#705).
  const [kept, setKept] = useState<
    Map<string, { card: SuggestionOut; position: number; outcome?: MatchOutcome; offers?: MatchOffers }>
  >(
    () => new Map(),
  );
  const keep = (card: SuggestionOut, outcome?: MatchOutcome, offers?: MatchOffers) =>
    setKept((m) => new Map(m).set(card.id, {
      card, outcome, offers, position: m.get(card.id)?.position ?? displayedIds.indexOf(rowType ? lineId(card.id) : card.id),
    }));
  const fetched = pages.data?.pages.flat() ?? [];
  const fetchedIds = new Set(fetched.map((c) => c.id));
  const cards = [...[...kept.values()].filter((k) => !fetchedIds.has(k.card.id)).map((k) => k.card), ...fetched];
  const [keptPairs, setKeptPairs] = useState<Map<string, { choices: MatchChoices; position: number }>>(
    () => new Map(),
  );
  const ambiguous = fetched.filter((card) => card.kind === "match" && card.draft.reason === "ambiguous");
  const competitors = useQueries({
    queries: ambiguous.map((card) => ({
      queryKey: ["suggestions", "competitor", card.id],
      enabled: !rowType || (card.attention_competitor === undefined && selection?.open === card.id),
      queryFn: async () => {
        const { data, error } = await api.GET("/matching/competing-proposal/{suggestion_id}", {
          params: { path: { suggestion_id: card.id } },
        });
        if (error) throw new Error(errorDetail(error));
        return data ?? null;
      },
    })),
  });
  const groupKey = (choices: MatchChoices) => choices.map((choice) => choice.suggestionId).sort().join("/");
  const grouped = new Map([...keptPairs].map(([key, { choices }]) => [key, choices]));
  ambiguous.forEach((card, i) => {
    const other = card.attention_competitor ?? competitors[i].data;
    if (!other) return;
    const choices: MatchChoices = [
      { suggestionId: card.id, matchId: other.source_match_id, draft: card.draft as unknown as MatchDraft },
      { suggestionId: other.suggestion_id, matchId: other.match_id, draft: other.draft as unknown as MatchDraft },
    ];
    choices.sort((a, b) => a.suggestionId.localeCompare(b.suggestionId));
    const key = groupKey(choices);
    if (grouped.has(key) || choices.some((choice) => kept.has(choice.suggestionId))) return;
    grouped.set(key, choices);
  });
  const byMember = new Map<string, string>();
  for (const [key, choices] of grouped) {
    for (const choice of choices) byMember.set(choice.suggestionId, key);
  }
  const pendingPairs = new Set(ambiguous.filter((_, i) => competitors[i].isLoading).map((card) => card.id));
  const renderedPairs = new Set<string>();
  const cardById = new Map(cards.map((card) => [card.id, card]));
  // A competing pair occupies one visible position even when both members
  // appeared in the response. Its first member identifies the rendered line.
  const lineId = (id: string) => grouped.get(byMember.get(id) ?? "")?.[0].suggestionId ?? id;
  const displayedIds = rowType
    ? insertRetainedRows([...new Set([...fetchedIds].map(lineId))], [
        ...[...kept.values()].map(({ card, position }) => ({ row: card.id, position })),
        ...[...keptPairs.values()].map(({ choices, position }) => ({ row: choices[0].suggestionId, position })),
      ], (id) => id)
    : [...new Set([...cardById.keys(), ...[...keptPairs.values()].map(({ choices }) => choices[0].suggestionId)])];
  // A card with a category chosen and not yet confirmed is the person's to
  // confirm: together the cards are confirmed as the schedules say.
  const [chosen, setChosen] = useState<ReadonlySet<string>>(() => new Set());
  const markChosen = (id: string, on: boolean) =>
    setChosen((ids) => {
      const next = new Set(ids);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  const bulk = fetched.filter((c) => !kept.has(c.id) && !chosen.has(c.id) && confirmableInBulk(c));
  const focusShown = !!focus && (byMember.has(focus) || (fetchedIds.has(focus) && !pendingPairs.has(focus)));
  useEffect(() => {
    if (focus && !focusShown && pages.hasNextPage && !pages.isFetchingNextPage)
      void pages.fetchNextPage();
  }, [focus, focusShown, pages]);
  useScrollToCard(focus, focusShown);
  const [bulkError, setBulkError] = useState<string | null>(null);
  const confirmAll = useMutation({
    mutationFn: async (batch: SuggestionOut[]) => {
      const failed: string[] = [];
      for (const card of batch) {
        const { data, error } = await api.POST("/suggestions/{suggestion_id}/decide", {
          params: { path: { suggestion_id: card.id } },
          body: { decision: "accept", reject_scope: "exact" },
        });
        if (error) failed.push(errorDetail(error));
        else keep(card, "accepted", { bankText: data?.match?.bank_text });
      }
      return failed;
    },
    onSuccess: (failed) => {
      setBulkError(failed.length ? `${failed.length} could not be confirmed: ${failed[0]}` : null);
      for (const key of ["suggestions", "late-bills", "schedules", "needs-review", "register"])
        qc.invalidateQueries({ queryKey: [key] });
    },
  });
  const confirmButton = kind === "match" && bulk.length > 1 ? (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            disabled={confirmAll.isPending}
            onClick={() => confirmAll.mutate(bulk)}
          >
            Confirm {bulk.length} with small differences
          </Button>
          {bulkError && <ErrorText>{bulkError}</ErrorText>}
        </div>
  ) : null;
  return (
    <div className="space-y-3">
      {pages.isPending && <p role="status">Loading suggestions…</p>}
      {pages.isSuccess && !pages.isPlaceholderData && total > 0 && !cards.length && !grouped.size && (
        <p role="status" className="text-sm text-muted-foreground">
          No open suggestions of this kind now.
        </p>
      )}
      {pages.error && (
        <>
          <ErrorText>{pages.error.message}</ErrorText>
          <Button variant="outline" onClick={() => pages.refetch()}>
            Retry suggestions
          </Button>
        </>
      )}
      {rowType && heading ? createPortal(confirmButton, heading) : confirmButton}
      {displayedIds.map((id) => {
        const key = byMember.get(id);
        if (key) {
          if (renderedPairs.has(key)) return null;
          renderedPairs.add(key);
          const choices = grouped.get(key)!;
          const focused = choices.some((choice) => choice.suggestionId === focus);
          const template = cards.find((card) => choices.some((choice) => choice.suggestionId === card.id));
          const individualCards = template && choices.map((choice) => {
            const card = cards.find((candidate) => candidate.id === choice.suggestionId)
              ?? { ...template, id: choice.suggestionId, draft: choice.draft };
            return <SuggestionCard key={card.id} suggestion={card} outcome={kept.get(card.id)?.outcome}
              matchOffers={kept.get(card.id)?.offers}
              onDecided={(outcome, offers) => keep(card, outcome, offers)}
              onChosen={(on) => markChosen(card.id, on)} />;
          });
          return (
            <div key={key} className={focused ? linkedCardClass : undefined}>
              {!rowType && choices.map((choice) => <div key={choice.suggestionId} id={attentionCardId(choice.suggestionId)} />)}
              <CompetingMatches
                choices={choices}
                rowId={rowType ? focused && focus ? focus : choices[0].suggestionId : undefined}
                individualCards={individualCards}
                onConfirmed={() => setKeptPairs((m) => new Map(m).set(key, {
                  choices, position: displayedIds.indexOf(id),
                }))}
                onUndone={() => setKeptPairs((m) => {
                  const next = new Map(m);
                  next.delete(key);
                  return next;
                })}
              />
            </div>
          );
        }
        const s = cardById.get(id);
        if (!s) return null;
        const lookup = competitors[ambiguous.findIndex((card) => card.id === s.id)];
        if (pendingPairs.has(s.id)) return <p key={s.id} role="status">Checking for competing matches…</p>;
        return (
          <div key={s.id} id={rowType ? undefined : attentionCardId(s.id)} className={s.id === focus ? linkedCardClass : undefined}>
            {lookup?.isError && (
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <ErrorText>Could not look up competing matches. {lookup.error.message}</ErrorText>
                <Button size="sm" variant="outline" onClick={() => void lookup.refetch()}>Retry comparison</Button>
              </div>
            )}
            <SuggestionCard
              suggestion={s}
              outcome={kept.get(s.id)?.outcome}
              matchOffers={kept.get(s.id)?.offers}
              onDecided={rowType || kind === "match" ? (outcome, offers) => keep(s, outcome, offers) : undefined}
              onChosen={(on) => markChosen(s.id, on)}
            />
          </div>
        );
      })}
      {pages.hasNextPage && (
        <Button
          variant="outline"
          disabled={pages.isFetchingNextPage}
          onClick={() => pages.fetchNextPage()}
        >
          Show {Math.min(size, total - fetched.length)} more of {total - fetched.length}
        </Button>
      )}
    </div>
  );
}

/** A type's suggestion cards: each kind it holds in the summary's order
 * (Confirm matches: confirmations, then price changes), each paged on
 * its own. A preview shows the first `limit` across the kinds. A linked
 * card is looked for only in its own kind: one read of the suggestion names
 * the kind when the type holds several, so no other kind pages for it. On
 * the page a kind stays once shown, so a decided card keeps its Undo when
 * the counts drop to zero. */
export function SuggestionCards({
  type,
  account,
  sort,
  focus,
  limit,
  rows = false,
}: {
  type: AttentionType;
  account: string;
  sort: Sort;
  focus: string | null;
  limit?: number;
  rows?: boolean;
}) {
  const drawn = type.kinds.filter((k) => CARD_KINDS.includes(k.kind));
  const several = drawn.length > 1;
  const linked = useQuery({
    queryKey: ["suggestion", focus],
    enabled: !!focus && several,
    queryFn: async () => {
      const { data, error } = await api.GET("/suggestions/{suggestion_id}", {
        params: { path: { suggestion_id: focus! } },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
  });
  const focusKind = !focus ? null : several ? (linked.data?.kind ?? null) : (drawn[0]?.kind ?? null);
  // A kind stays once shown (on the page and in a preview), so a card just
  // decided keeps its outcome and Undo when its kind's count drops to zero.
  const [seen, setSeen] = useState<Set<string>>(() => new Set());
  const listed = drawn.filter((k) => k.count > 0 || seen.has(k.kind));
  let left = limit ?? Infinity;
  const kinds = listed
    .map((k) => {
      if (limit !== undefined && k.count === 0)
        // Emptied in a preview: kept mounted (its read now finds nothing),
        // taking none of the preview's places.
        return { ...k, take: 1 };
      const take = Math.min(left, Math.max(k.count, limit === undefined ? 1 : 0));
      left -= take;
      return { ...k, take };
    })
    .filter((k) => k.take > 0);
  useEffect(() => {
    const fresh = kinds.filter((k) => !seen.has(k.kind));
    if (fresh.length) setSeen((was) => new Set([...was, ...fresh.map((k) => k.kind)]));
  }, [kinds, seen]);
  if (!kinds.length)
    return (
      <p role="status" className="text-sm text-muted-foreground">
        No open suggestions here now.
      </p>
    );
  return (
    <div className={rows ? undefined : "space-y-3"}>
      {kinds.map((k) => (
        <KindCards
          key={k.kind}
          kind={k.kind as Kind}
          rowType={rows ? type.key : undefined}
          total={k.count}
          account={account}
          sort={sort}
          focus={k.kind === focusKind ? focus : null}
          limit={limit === undefined ? undefined : k.take}
        />
      ))}
    </div>
  );
}

/* ------------------------------------------------- the Dashboard's cards */

/** An outline button's look for a link that stays a link (same destination
 * as the plain link it replaces). */
export const buttonLink = buttonVariants({ variant: "outline", size: "sm" });

/** The Dashboard card's items (#770): small cards of one shape, two or three
 * across on a wide screen and stacked on a phone. */
export function CompactGrid({ children, label }: { children: React.ReactNode; label?: string }) {
  return (
    <ul aria-label={label} className="grid grid-cols-[repeat(auto-fill,minmax(min(100%,15rem),1fr))] gap-3">
      {children}
    </ul>
  );
}

/** One small card: a name, the account (when the name is not the account),
 * one line of fact, labels, and the item's own button or link at the
 * bottom, so cards in a row line up whatever their text. */
export function CompactCard({
  name,
  account,
  fact,
  badges,
  action,
}: {
  name: React.ReactNode;
  account?: React.ReactNode;
  fact: React.ReactNode;
  badges?: React.ReactNode;
  action: React.ReactNode;
}) {
  return (
    <li className="min-w-0">
      <Card className="flex h-full flex-col gap-1 rounded-lg p-3 text-sm sm:p-3">
        <p className="break-words font-semibold">{name}</p>
        {account && <p className="break-words text-xs text-muted-foreground">{account}</p>}
        <p className="break-words text-xs text-muted-foreground">{fact}</p>
        {badges && <div className="flex flex-wrap gap-1">{badges}</div>}
        <div className="mt-auto flex flex-wrap items-center gap-2 pt-2">{action}</div>
      </Card>
    </li>
  );
}

/** Split entries to merge (#1042, #1186) as small cards: one per
 * destination account, its supported combinations counted, and Review, which
 * opens the page on that account's item (each combination's evidence and
 * its own Review are there). */
export function SplitEntriesCards({ groups }: { groups: SplitEntries[] }) {
  return (
    <CompactGrid>
      {groups.map((g) => (
        <CompactCard
          key={g.account_id}
          name={g.account_name}
          fact={[
            (g.combinations ?? []).length > 0 && plural((g.combinations ?? []).length, "combined match", "combined matches"),
            (g.undone ?? []).length > 0 && `${plural((g.undone ?? []).length, "match", "matches")} undone by the bank`,
          ]
            .filter(Boolean)
            .join(" · ")}
          action={
            <Link
              className={buttonLink}
              to={attentionPath("split_entries", g.account_id)}
              aria-label={`Review split entries: ${g.account_name}`}
            >
              Review
            </Link>
          }
        />
      ))}
    </CompactGrid>
  );
}

/** Late bills (or with `entries` unmatched entries) as small cards, each
 * with the same name link and actions as the page's list. The open action's
 * panel takes the full width below the cards. */
export function LateBillCards({
  bills,
  entries = false,
  empty = null,
}: {
  bills: Bill[];
  entries?: boolean;
  empty?: React.ReactNode;
}) {
  const actions = useBillActions(entries);
  const open = actions.active ? bills.find((b) => b.transaction_id === actions.active?.id) : undefined;
  return (
    <div className="space-y-3">
      <BillNotices actions={actions} />
      {bills.length === 0 ? (
        empty
      ) : (
        <CompactGrid>
          {bills.map((b) => (
            <CompactCard
              key={b.transaction_id}
              name={
                <Link className={nameLink} to={billPath(b)}>
                  {billName(b, entries)}
                </Link>
              }
              account={b.account_name}
              fact={<LateBillFacts bill={b} unbroken entry={entries} />}
              badges={
                b.schedule_status === "paused" ? (
                  <LateBillBadges bill={b} />
                ) : undefined
              }
              action={<BillButtons bill={b} actions={actions} />}
            />
          ))}
        </CompactGrid>
      )}
      {open && actions.active && (
        <BillPanel
          key={`${open.transaction_id}-${actions.active.panel}`}
          bill={open}
          panel={actions.active.panel}
          actions={actions}
        />
      )}
    </div>
  );
}

/** A review type's accounts as small cards: the account, its count in
 * words, and Open in register. */
export function ReviewAccountCards({
  rows,
  type,
}: {
  rows: { account: ReviewAccount; count: number }[];
  type: ReviewKey;
}) {
  return (
    <CompactGrid>
      {rows.map(({ account: a, count }) => (
        <CompactCard
          key={a.account_id}
          name={a.name}
          fact={reviewCount(type, count)}
          action={
            <Link className={buttonLink} aria-label={`Open in register: ${a.name}`} to={registerPath(a.account_id)}>
              Open in register
            </Link>
          }
        />
      ))}
    </CompactGrid>
  );
}

/** The link from a Dashboard panel to the page filtered to its type, shown
 * only when the panel left items out (#770): `text` says what the person
 * gets ("See all 5 late bills", "See all 11 accounts"); the accessible name
 * adds which type and where it opens. */
export function SeeAllLink({ type, text }: { type: AttentionType; text: string }) {
  return (
    <div className="flex justify-end">
      <Link
        to={attentionPath(type.key)}
        className="text-sm text-primary underline"
        aria-label={`${text}: ${type.title}, on the Needs attention page`}
      >
        {text}
      </Link>
    </div>
  );
}

/* ------------------------------------------------- bank connections */

/** The bank logins that need the person (#688), from the feed inventory:
 * each login whose `action` is set, SimpleFIN and Plaid alike, and a
 * connection whose service refused Purser's own access (#1098). */
export const attentionInventoryQuery = {
  queryKey: ["inventory", "attention"],
  queryFn: async () => {
    const { data, error } = await api.GET("/connections/inventory", {
      params: { query: { attention: true } },
    });
    if (error) throw new Error(errorDetail(error));
    return data ?? [];
  },
};

export function useBankLogins(attention = false) {
  return useQuery({
    ...(attention ? attentionInventoryQuery : inventoryQuery),
    select: (data: components["schemas"]["InventoryConnectionOut"][]) =>
      data.flatMap((c, i) => [
        ...(c.access_refused
          ? [
              {
                key: `${c.connection_id ?? i}-access`,
                connection: c.connection_id,
                account: null,
                institution: "SimpleFIN Bridge",
                message: c.access_refused,
                action: "simplefin_bridge" as const,
              },
            ]
          : []),
        ...c.logins.flatMap((login, j) => {
          const action = login.action;
          return action
            ? [
                {
                  key: login.attention_id ?? `${c.connection_id ?? i}-${login.conn_id ?? j}`,
                  connection: c.connection_id,
                  account: login.account_id ?? null,
                  institution: login.institution ?? (login.issue?.code === "con.access" ? "SimpleFIN Bridge" : "Unknown bank"),
                  message: login.issue?.message ?? null,
                  action,
                },
              ]
            : [];
        }),
      ]),
  });
}

type BankLogin = NonNullable<ReturnType<typeof useBankLogins>["data"]>[number];

/** What the person does about a login, as a link or in words. */
function BankLoginAction({ login, compact = false }: { login: BankLogin; compact?: boolean }) {
  if (login.account && login.action === "relink")
    return <Link className={compact ? buttonLink : "text-primary underline"}
      to={`/accounts/${encodeURIComponent(login.account)}?feed_settings=1`}>Resolve sync problem</Link>;
  if (login.action === "retry")
    return <Link className={compact ? buttonLink : "text-primary underline"}
      to="/settings/connections">Open Connections</Link>;
  if (login.action === "repair")
    return (
      <Link
        className={compact ? buttonLink : "text-primary underline"}
        to="/settings/connections"
        aria-label={`Repair in Connections: ${login.institution}`}
      >
        Repair in Connections
      </Link>
    );
  if (login.action === "simplefin_bridge") return <span>Sign in again at SimpleFIN Bridge</span>;
  return <span>Plaid no longer has this link: link it again in Connections</span>;
}

/** The Needs attention page's list of bank logins that need the person. */
export function BankConnectionsList({ logins, focus }: { logins: BankLogin[]; focus: string | null }) {
  useScrollToCard(focus, logins.some((login) => login.key === focus));
  return logins.map((login) => (
    <AttentionRow key={login.key} id={login.key} name={login.institution} why={login.message}
      actions={<BankLoginAction login={login} compact />}
      details={login.message ? <p>{login.message}</p> : undefined}
    />
  ));
}

/** Active rules whose target account is closed (#1105, decision 201): they
 * file nothing until the account is reopened or the rule changed. */
export function useClosedTargetRules() {
  return useQuery({
    ...rulesQuery,
    select: (rules: Rule[]) => rules.filter((r) => r.state === "active" && r.target_closed),
  });
}

/** The warning for one such rule, in the server's words (attention.py). */
export function closedRuleTarget(rule: Rule): string {
  return rule.action.replace(/^-> \[?/, "").replace(/\]$/, "");
}

export function closedTargetMessage(rule: Rule): string {
  const target = closedRuleTarget(rule);
  return `Rule ${rule.predicate} sends rows to ${target}, which is closed: reopen the account or change the rule.`;
}

export function ClosedTargetRulesList({ rules, focus, rows = false }: { rules: Rule[]; focus?: string | null; rows?: boolean }) {
  const accounts = useQuery({ ...accountNamesQuery, enabled: rows });
  useScrollToCard(focus ?? null, rules.some((r) => r.id === focus));
  if (rows) return rules.map((rule) => (
    <AttentionRow key={rule.id} id={rule.id} name={rule.predicate}
      why={`Files to ${namesFrom([accounts.data])(closedRuleTarget(rule))}, which is closed`}
      actions={<Link className={buttonLink} to="/settings/rules">Rules</Link>}
    />
  ));
  return (
    <ul className="space-y-2 text-sm">
      {rules.map((r) => (
        <li key={r.id} className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <span>{closedTargetMessage(r)}</span>
          <Link className="text-primary underline" to="/settings/rules">
            Rules
          </Link>
        </li>
      ))}
    </ul>
  );
}

/** The Dashboard card's bank logins as small cards. */
export function BankConnectionCards({ logins }: { logins: BankLogin[] }) {
  return (
    <CompactGrid>
      {logins.map((l) => (
        <CompactCard
          key={l.key}
          name={l.institution}
          fact={l.message ?? "This bank login needs you."}
          action={<BankLoginAction login={l} compact />}
        />
      ))}
    </CompactGrid>
  );
}

/* ---------------------------------------------------------- stale prices */

type PortfolioAccount = components["schemas"]["PortfolioAccountOut"];
type PortfolioLine = components["schemas"]["PortfolioLineOut"];
/** An account with its holdings valued at a stale price (#1457). */
export type StaleAccount = { account: PortfolioAccount; lines: PortfolioLine[] };

/** Stale prices (#1457, decision 399): the Holdings page's read
 * (GET /holdings/portfolio), each open brokerage account with its lines
 * the server flags `stale_price`; `account` keeps one. */
export function useStalePrices(account: string) {
  return useQuery({
    ...portfolioQuery({}),
    select: (data: components["schemas"]["PortfolioOut"]): StaleAccount[] =>
      data.accounts
        .filter((a) => !account || a.account_id === account)
        .map((a) => ({ account: a, lines: a.lines.filter((l) => l.stale_price) }))
        .filter((a) => a.lines.length > 0),
  });
}

/** Each account with holdings on an old price: every such line with the
 * value at that price and the price's date, and Record price, which opens
 * a small form for a newer close (POST /prices, as MCP record_price);
 * Open holdings goes to the account. */
export function StalePricesList({ accounts, focus }: { accounts: StaleAccount[]; focus: string | null }) {
  type HoldingRow = { line: PortfolioLine; account: PortfolioAccount };
  const [recorded, setRecorded] = useState<Map<string, RetainedAttentionRow<HoldingRow>>>(() => new Map());
  const live = accounts.flatMap(({ account, lines }) => lines.map((line) => ({ line, account })));
  const keyOf = ({ account, line }: HoldingRow) => `${account.account_id}/${line.symbol}`;
  const shown = insertRetainedRows(live, recorded.values(), keyOf);
  useScrollToCard(focus, shown.some(({ account }) => account.account_id === focus));
  const namedAccounts = new Set<string>();
  return shown.map((row, position) => {
    const key = keyOf(row);
    const accountId = row.account.account_id;
    const id = namedAccounts.has(accountId) ? key : accountId;
    namedAccounts.add(accountId);
    return (
      <StalePriceLine key={key} id={id} {...row}
        recorded={recorded.has(key)}
        onRecorded={() => setRecorded((old) => new Map(old).set(key, { row, position }))} />
    );
  });
}

function StalePriceLine({ line, account, id, recorded, onRecorded }: {
  line: PortfolioLine; account: PortfolioAccount; id: string; recorded: boolean; onRecorded: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const selection = useContext(AttentionRows);
  return (
    <AttentionRow id={id} name={account.name}
      why={`${line.symbol} · valued at the price of ${formatDate(line.price_as_of)}`}
      amount={formatMoney(line.market_value, { currency: account.currency })}
      result={recorded && <span role="status">Price recorded</span>}
      actions={<>
        {!recorded && <Button size="sm" variant="outline" aria-label={`Record price: ${line.symbol}`}
          onClick={() => { setEditing(true); selection?.setOpen(id); }}>Record price</Button>}
        <Link className={buttonLink} to={holdingsTabPath(account.account_id)}
          aria-label={`Open holdings: ${account.name}`}>Open holdings</Link>
      </>}
      details={editing
        ? <RecordPriceForm symbol={line.symbol} onDone={() => setEditing(false)}
            onSaved={() => { setEditing(false); onRecorded(); }} />
        : <p>{line.symbol}</p>}
    />
  );
}

/** A newer close of `symbol`, by hand: its price per share and its date
 * (the ledger day unless changed; never later). Every holding of the
 * symbol is valued from it. */
function RecordPriceForm({ symbol, onDone, onSaved }: { symbol: string; onDone: () => void; onSaved: () => void }) {
  const today = useLedgerToday();
  const [date, setDate] = useState(today);
  const [close, setClose] = useState("");
  const qc = useQueryClient();
  const record = useMutation({
    mutationFn: async () => {
      const { error } = await api.POST("/prices", { body: { symbol, date, close: close.trim() } });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      for (const key of ["holdings-portfolio", "holdings-summary", "positions", "accounts", "account"])
        void qc.invalidateQueries({ queryKey: [key] });
      onSaved();
    },
  });
  return (
    <form
      className="flex flex-wrap items-end gap-2"
      aria-label={`Record price: ${symbol}`}
      onSubmit={(e) => {
        e.preventDefault();
        record.mutate();
      }}
    >
      <label className="space-y-1 text-xs">
        <span className="block text-muted-foreground">Price per share</span>
        <Input
          className="w-32"
          inputMode="decimal"
          placeholder="12.34"
          value={close}
          onChange={(e) => setClose(e.target.value)}
          autoFocus
        />
      </label>
      <label className="space-y-1 text-xs">
        <span className="block text-muted-foreground">Date</span>
        <Input className="w-44" type="date" max={today} value={date} onChange={(e) => setDate(e.target.value)} />
      </label>
      <Button type="submit" size="sm" disabled={record.isPending || !close.trim() || !date}>
        Save price
      </Button>
      <Button type="button" size="sm" variant="ghost" onClick={onDone}>
        Cancel
      </Button>
      {record.error && <ErrorText>{record.error.message}</ErrorText>}
    </form>
  );
}
