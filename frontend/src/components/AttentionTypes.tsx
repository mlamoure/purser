/* What each Needs attention type shows (#750, decision 154), shared by the
 * Needs attention page and its Dashboard preview so both use the same
 * components and buttons. The summary (lib/attention.ts) says which types
 * there are, their words and counts and which suggestion kinds each holds;
 * the items come from the reads the Dashboard card always used
 * (/suggestions, /matching/unmatched, /matching/auto-confirmed and
 * /suggestions/attached-automatically, /transactions/review-summary, and
 * /merges for the split entries to merge, #1042). The only knowledge kept here is which
 * component draws which kind of item, as before. */

import { useEffect, useState } from "react";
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
import { formatMoney } from "../lib/money";
import { formatDate } from "../lib/dates";
import { ATTENTION_KEY, attentionPath, type AttentionType } from "../lib/attention";
import { cn } from "../lib/utils";
import { EstimatedAmount } from "./EstimatedAmount";
import { Hint } from "./Tooltip";
import {
  confirmableInBulk,
  matchDifference,
  type MatchOutcome,
  type MatchDraft,
  SuggestionCard,
  type SuggestionOut,
} from "./SuggestionCard";
import type { BankTextAnswer } from "./BankTextOffer";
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
type Kind = SuggestionOut["kind"];
export type Sort = "oldest" | "confidence" | "difference";

/** The suggestion kinds SuggestionCard draws. A kind outside it (one a newer
 * server adds) still shows its type, title, help and count. */
const CARD_KINDS: readonly string[] = [
  "match",
  "transfer_pair",
  "split",
  "schedule",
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
export function useReviewSummary() {
  return useQuery({
    queryKey: ["needs-review", "summary"],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/review-summary");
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
  const amount = b.amount_estimated ? <EstimatedAmount value={b.amount} /> : formatMoney(b.amount);
  const when = `${entry ? "dated" : "expected"} ${formatDate(b.date)}`;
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

/** A late bill's estimate and paused-schedule labels. */
function LateBillBadges({ bill: b }: { bill: Bill }) {
  return (
    <>
      {(b.amount_estimated || b.date_estimated) && <Badge variant="amber">Estimate</Badge>}
      {b.schedule_status === "paused" && <Badge>Scheduled transaction paused</Badge>}
    </>
  );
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
  return (
    <div className="space-y-2">
      <BillNotices actions={actions} />
      {bills.length === 0 ? (
        empty
      ) : (
        <ul className="space-y-2">
          {bills.map((b) => (
            <li
              key={b.transaction_id}
              id={attentionCardId(b.transaction_id)}
              className={`space-y-2 rounded-lg border border-border bg-card p-3 text-sm ${b.transaction_id === focus ? linkedCardClass : ""}`}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0 break-words">
                  <p>
                    <Link className={nameLink} to={billPath(b)}>
                      {billName(b, entries)}
                    </Link>
                  </p>
                  <p className="text-xs text-muted-foreground">
                    {b.account_name} · <LateBillFacts bill={b} entry={entries} />
                  </p>
                  <LateBillBadges bill={b} />
                </div>
                <BillButtons bill={b} actions={actions} />
              </div>
              {actions.active?.id === b.transaction_id && (
                <BillPanel key={actions.active.panel} bill={b} panel={actions.active.panel} actions={actions} />
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** What was done automatically this week: each scheduled payment
 * matched on its own at another amount (#705, decisions 142 and 456), with its
 * difference and Send to review, and each bank row attached to the split
 * line it was the other side of (#627, decision 180), with Undo. */
export function AutoConfirmedList({ rows, focus }: { rows: DoneRow[]; focus: string | null }) {
  const idOf = (r: DoneRow) => (r.kind === "rule" ? r.row.match_id : r.row.suggestion_id);
  useScrollToCard(focus, rows.some((r) => idOf(r) === focus));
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
    mutationFn: async (matchId: string) => {
      const { error: err } = await api.POST("/matching/{match_id}/review", {
        params: { path: { match_id: matchId } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
    onError: (e: Error) => setError(e.message),
  });
  const undo = useMutation({
    mutationFn: async (suggestionId: string) => {
      const { error: err } = await api.POST("/suggestions/{suggestion_id}/undo", {
        params: { path: { suggestion_id: suggestionId } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
    onError: (e: Error) => setError(e.message),
  });
  return (
    <>
      <ul className="divide-y divide-border">
        {rows.map((item) => {
          const id = idOf(item);
          const cls = `flex flex-wrap items-center justify-between gap-2 py-2 text-sm ${id === focus ? linkedCardClass : ""}`;
          if (item.kind === "split_backing") {
            const r = item.row;
            return (
              <li key={id} id={attentionCardId(id)} className={cls}>
                <div className="min-w-0 break-words">
                  <p className="font-medium">{r.label}</p>
                  <p className="text-xs text-muted-foreground">
                    {r.account_name} · <span className="font-medium tabular-nums text-foreground">{formatMoney(r.posted_amount)}</span> on{" "}
                    {formatDate(r.posted_date)} · attached to the split of{" "}
                    {formatDate(r.split_date)}
                  </p>
                </div>
                <Hint text="Detach the row from the split line; it comes back as it was and is never attached to that line again automatically">
                  <Button size="sm" variant="ghost" disabled={undo.isPending} onClick={() => undo.mutate(id)}>
                    Undo
                  </Button>
                </Hint>
              </li>
            );
          }
          const r = item.row;
          return (
            <li key={id} id={attentionCardId(id)} className={cls}>
              <div className="min-w-0 break-words">
                <p className="font-medium">{r.label}</p>
                <p className="text-xs text-muted-foreground">
                  {r.account_name} · <span className="font-medium tabular-nums text-foreground">{formatMoney(r.posted_amount)}</span> on {formatDate(r.posted_date)}{" "}
                  ·{" "}
                  {
                    matchDifference({
                      expected_id: "",
                      posted_id: r.match_id,
                      account: "",
                      label: r.label,
                      expected_date: r.expected_date,
                      expected_amount: r.expected_amount,
                      posted_date: r.posted_date,
                      posted_amount: r.posted_amount,
                      variance: r.variance,
                    }).text
                  }
                </p>
              </div>
              <Button
                size="sm"
                variant="ghost"
                disabled={review.isPending}
                onClick={() => review.mutate(r.match_id)}
              >
                Send to review
              </Button>
            </li>
          );
        })}
      </ul>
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
  return (
    <ul className="divide-y divide-border">
      {rows.map(({ account: a, count }) => (
        <li key={a.account_id} className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-2 text-sm">
          <span className="min-w-0 break-words">
            {a.name}
            <span className="text-muted-foreground"> · {reviewCount(type, count)}</span>
          </span>
          <Link
            className="text-primary underline"
            aria-label={`Open in register: ${a.name}`}
            to={registerPath(a.account_id)}
          >
            Open in register
          </Link>
        </li>
      ))}
    </ul>
  );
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
}: {
  other: ReviewSummary["uncategorized_other"];
  account: string;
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
    <div className="space-y-2">
      <p className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-sm">
        {!account && (
          <span>
            <span className="font-medium">{other.count}</span>{" "}
            {other.count === 1 ? "transaction" : "transactions"}, {formatDate(other.oldest_date)} to{" "}
            {formatDate(other.newest_date)}
          </span>
        )}
        <Link className="text-primary underline" to={uncategorizedOtherPath(other.q, account)}>
          Show them
        </Link>
      </p>
      {done ? (
        <p role="status" className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
          <span>
            {done.until ? `Snoozed until ${formatDate(done.until)}.` : "Hidden. It won't show here again."}
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={dismiss.isPending}
            onClick={() => dismiss.mutate("restore")}
          >
            Undo
          </Button>
        </p>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={dismiss.isPending}
            onClick={() => dismiss.mutate("snooze")}
          >
            Snooze 30d
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={dismiss.isPending}
            onClick={() => dismiss.mutate("never")}
          >
            Don't show this again
          </Button>
        </div>
      )}
      {dismiss.error && <ErrorText>{dismiss.error.message}</ErrorText>}
    </div>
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
}: {
  kind: Kind;
  total: number;
  account: string;
  sort: Sort;
  focus: string | null;
  /** A preview: only this many cards, no paging. */
  limit?: number;
}) {
  const qc = useQueryClient();
  const size = limit ?? 10;
  const pages = useInfiniteQuery({
    queryKey: ["suggestions", kind, account, sort, size],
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
    Map<string, { card: SuggestionOut; outcome?: MatchOutcome; bankText?: BankTextAnswer }>
  >(
    () => new Map(),
  );
  const keep = (card: SuggestionOut, outcome?: MatchOutcome, bankText?: BankTextAnswer) =>
    setKept((m) => new Map(m).set(card.id, { card, outcome, bankText }));
  const fetched = pages.data?.pages.flat() ?? [];
  const fetchedIds = new Set(fetched.map((c) => c.id));
  const cards = [...[...kept.values()].filter((k) => !fetchedIds.has(k.card.id)).map((k) => k.card), ...fetched];
  const [keptPairs, setKeptPairs] = useState<Map<string, MatchChoices>>(() => new Map());
  const ambiguous = fetched.filter((card) => card.kind === "match" && card.draft.reason === "ambiguous");
  const competitors = useQueries({
    queries: ambiguous.map((card) => ({
      queryKey: ["suggestions", "competitor", card.id],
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
  const grouped = new Map(keptPairs);
  ambiguous.forEach((card, i) => {
    const other = competitors[i].data;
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
  const pendingPairs = new Set(ambiguous.filter((_, i) => competitors[i].isPending).map((card) => card.id));
  const renderedPairs = new Set<string>();
  const cardById = new Map(cards.map((card) => [card.id, card]));
  const displayedIds = new Set([...cardById.keys(), ...[...keptPairs.values()].map(([first]) => first.suggestionId)]);
  const bulk = fetched.filter((c) => !kept.has(c.id) && confirmableInBulk(c));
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
        else keep(card, "accepted", data?.match?.bank_text);
      }
      return failed;
    },
    onSuccess: (failed) => {
      setBulkError(failed.length ? `${failed.length} could not be confirmed: ${failed[0]}` : null);
      for (const key of ["suggestions", "late-bills", "schedules", "needs-review", "register"])
        qc.invalidateQueries({ queryKey: [key] });
    },
  });
  return (
    <div className="space-y-3">
      {pages.isPending && <p role="status">Loading suggestions…</p>}
      {pages.isSuccess && !pages.isPlaceholderData && !cards.length && !grouped.size && (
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
      {kind === "match" && bulk.length > 1 && (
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
      )}
      {[...displayedIds].map((id) => {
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
              bankText={kept.get(card.id)?.bankText}
              onDecided={(outcome) => keep(card, outcome)} />;
          });
          return (
            <div key={key} className={focused ? linkedCardClass : undefined}>
              {choices.map((choice) => <div key={choice.suggestionId} id={attentionCardId(choice.suggestionId)} />)}
              <CompetingMatches
                choices={choices}
                individualCards={individualCards}
                onConfirmed={() => setKeptPairs((m) => new Map(m).set(key, choices))}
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
          <div key={s.id} id={attentionCardId(s.id)} className={s.id === focus ? linkedCardClass : undefined}>
            {lookup?.isError && (
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <ErrorText>Could not look up competing matches. {lookup.error.message}</ErrorText>
                <Button size="sm" variant="outline" onClick={() => void lookup.refetch()}>Retry comparison</Button>
              </div>
            )}
            <SuggestionCard
              suggestion={s}
              outcome={kept.get(s.id)?.outcome}
              bankText={kept.get(s.id)?.bankText}
              onDecided={kind === "match" ? (outcome) => keep(s, outcome) : undefined}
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
}: {
  type: AttentionType;
  account: string;
  sort: Sort;
  focus: string | null;
  limit?: number;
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
    <div className="space-y-3">
      {kinds.map((k) => (
        <KindCards
          key={k.kind}
          kind={k.kind as Kind}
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
            (g.undone ?? []).length > 0 && `${plural((g.undone ?? []).length, "merge", "merges")} undone by the bank`,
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
                b.amount_estimated || b.date_estimated || b.schedule_status === "paused" ? (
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
export function useBankLogins() {
  return useQuery({
    ...inventoryQuery,
    select: (data: components["schemas"]["InventoryConnectionOut"][]) =>
      data.flatMap((c, i) => [
        ...(c.access_refused
          ? [
              {
                key: `${c.connection_id ?? i}-access`,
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
                  key: `${c.connection_id ?? i}-${login.conn_id ?? j}`,
                  institution: login.institution ?? "Unknown bank",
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
export function BankConnectionsList({ logins }: { logins: BankLogin[] }) {
  return (
    <ul className="space-y-2 text-sm">
      {logins.map((l) => (
        <li key={l.key} className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <span className="font-medium">{l.institution}</span>
          {l.message && <span className="text-muted-foreground">{l.message}</span>}
          <BankLoginAction login={l} />
        </li>
      ))}
    </ul>
  );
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
export function closedTargetMessage(rule: Rule): string {
  const target = rule.action.replace(/^-> \[?/, "").replace(/\]$/, "");
  return `Rule ${rule.predicate} sends rows to ${target}, which is closed: reopen the account or change the rule.`;
}

export function ClosedTargetRulesList({ rules }: { rules: Rule[] }) {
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
  useScrollToCard(focus, accounts.some((a) => a.account.account_id === focus));
  return (
    <ul className="space-y-3">
      {accounts.map(({ account, lines }) => (
        <li
          key={account.account_id}
          id={attentionCardId(account.account_id)}
          className={`space-y-2 rounded-lg border border-border bg-card p-3 text-sm ${account.account_id === focus ? linkedCardClass : ""}`}
        >
          <p className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
            <span className="font-medium">{account.name}</span>
            <Link
              className="text-primary underline"
              to={holdingsTabPath(account.account_id)}
              aria-label={`Open holdings: ${account.name}`}
            >
              Open holdings
            </Link>
          </p>
          <ul className="space-y-2">
            {lines.map((line) => (
              <StalePriceLine key={line.symbol} line={line} currency={account.currency} />
            ))}
          </ul>
        </li>
      ))}
    </ul>
  );
}

function StalePriceLine({ line, currency }: { line: PortfolioLine; currency: string }) {
  const [open, setOpen] = useState(false);
  return (
    <li className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="min-w-0 break-words">
          <span className="font-medium">{line.symbol}</span>{" "}
          <span className="text-muted-foreground">
            · {formatMoney(line.market_value, { currency })} at the price of {formatDate(line.price_as_of)}
          </span>
        </p>
        <Button
          size="sm"
          variant="outline"
          aria-expanded={open}
          aria-label={`Record price: ${line.symbol}`}
          onClick={() => setOpen((was) => !was)}
        >
          Record price
        </Button>
      </div>
      {open && <RecordPriceForm symbol={line.symbol} onDone={() => setOpen(false)} />}
    </li>
  );
}

/** A newer close of `symbol`, by hand: its price per share and its date
 * (the ledger day unless changed; never later). Every holding of the
 * symbol is valued from it. */
function RecordPriceForm({ symbol, onDone }: { symbol: string; onDone: () => void }) {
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
      onDone();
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
