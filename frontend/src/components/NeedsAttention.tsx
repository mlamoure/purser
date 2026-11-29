import { useEffect, useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { formatMoney } from "../lib/money";
import { EstimatedAmount } from "./EstimatedAmount";
import { formatDate } from "../lib/dates";
import {
  confirmableInBulk,
  matchDifference,
  type MatchOutcome,
  SuggestionCard,
  type SuggestionOut,
} from "./SuggestionCard";
import { Badge, Button, Card, CardTitle, ErrorText } from "./ui";
import {
  attentionCardId,
  linkedCardClass,
  useAttentionTarget,
  reviewRedirect,
  useScrollToCard,
} from "./attentionLink";
import type { components } from "../api/schema";

type RuleConfirmed = components["schemas"]["RuleConfirmedOut"];
type Sort = "oldest" | "confidence" | "difference";

type Kind =
  | "match"
  | "price_change"
  | "schedule"
  | "transfer_link"
  | "transfer_pair"
  | "split"
  | "trade_rule";
const groups: { kind: Kind; title: string; help: string }[] = [
  {
    kind: "match",
    title: "Confirm scheduled transactions",
    help: "These posted at your bank. Confirm each is the one you scheduled.",
  },
  {
    kind: "price_change",
    title: "Price changes",
    help: "A fixed bill now posts at a new amount.",
  },
  {
    kind: "transfer_pair",
    title: "Possible transfers",
    help: "Check whether two bank transactions are one movement between your accounts.",
  },
  {
    kind: "split",
    title: "Split like last time",
    help: "Split a new bank row the way you split this payee's last one.",
  },
  {
    kind: "schedule",
    title: "Suggested scheduled transactions",
    help: "Add a pattern Purser found to your forecast.",
  },
  {
    kind: "transfer_link",
    title: "Transfer rules",
    help: "Review a reusable rule; creating a draft does not activate it.",
  },
  {
    kind: "trade_rule",
    title: "Securities trade rules",
    help: "Mark rows like the one you marked as a buy or sell; creating a draft does not activate it.",
  },
];
const selectClass = "h-9 min-w-0 max-w-full rounded-md border border-border bg-card px-2 text-sm";

/** Why rows need review (decision 141), e.g. "3 with no category · 1
 * reconciliation adjustment"; a reason with no rows is left out. */
function reasonBreakdown(counts: {
  uncategorized: number;
  reconciliation_adjustments: number;
}): string {
  const parts: string[] = [];
  if (counts.uncategorized > 0) parts.push(`${counts.uncategorized} with no category`);
  if (counts.reconciliation_adjustments > 0)
    parts.push(
      `${counts.reconciliation_adjustments} reconciliation adjustment${counts.reconciliation_adjustments === 1 ? "" : "s"}`,
    );
  return parts.join(" · ");
}

function Cards({
  kind,
  total,
  account,
  sort,
  focus,
}: {
  kind: Kind;
  total: number;
  account: string;
  sort: Sort;
  /** A linked card (#719): pages load until it is shown, then it scrolls into view. */
  focus: string | null;
}) {
  const qc = useQueryClient();
  const pages = useInfiniteQuery({
    queryKey: ["suggestions", kind, account, sort],
    initialPageParam: 0,
    queryFn: async ({ pageParam }) => {
      const { data, error } = await api.GET("/suggestions", {
        params: {
          query: {
            kind,
            limit: 10,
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
      const loaded = all.reduce((n, page) => n + page.length, 0);
      return last.length === 10 && loaded < total ? loaded : undefined;
    },
  });
  // A match card someone just decided leaves the server's list at once; it
  // stays here, decided, so its Undo is still in reach (#705).
  const [kept, setKept] = useState<Map<string, { card: SuggestionOut; outcome?: MatchOutcome }>>(
    () => new Map(),
  );
  const keep = (card: SuggestionOut, outcome?: MatchOutcome) =>
    setKept((m) => new Map(m).set(card.id, { card, outcome }));
  const fetched = pages.data?.pages.flat() ?? [];
  const fetchedIds = new Set(fetched.map((c) => c.id));
  const cards = [...[...kept.values()].filter((k) => !fetchedIds.has(k.card.id)).map((k) => k.card), ...fetched];
  const bulk = fetched.filter((c) => !kept.has(c.id) && confirmableInBulk(c));
  const focusShown = !!focus && fetchedIds.has(focus);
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
        const { error } = await api.POST("/suggestions/{suggestion_id}/decide", {
          params: { path: { suggestion_id: card.id } },
          body: { decision: "accept", reject_scope: "exact" },
        });
        if (error) failed.push(errorDetail(error));
        else keep(card, "accepted");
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
    <div className="mt-3 space-y-3">
      {pages.isPending && <p role="status">Loading suggestions…</p>}
      {pages.isSuccess && !cards.length && (
        <p role="status" className="text-sm text-muted-foreground">
          No open suggestions in this group.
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
      {cards.map((s) => (
        <div key={s.id} id={attentionCardId(s.id)} className={s.id === focus ? linkedCardClass : undefined}>
          <SuggestionCard
            suggestion={s}
            outcome={kept.get(s.id)?.outcome}
            onDecided={kind === "match" ? (outcome) => keep(s, outcome) : undefined}
          />
        </div>
      ))}
      {pages.hasNextPage && (
        <Button
          variant="outline"
          disabled={pages.isFetchingNextPage}
          onClick={() => pages.fetchNextPage()}
        >
          Show {Math.min(10, total - fetched.length)} more of {total - fetched.length}
        </Button>
      )}
    </div>
  );
}

/** What schedules' auto-confirm rules settled this week (#705, decision 142):
 * each difference nobody reviewed, with Send to review. */
function AutoConfirmed({ rows, focus }: { rows: RuleConfirmed[]; focus: string | null }) {
  useScrollToCard(focus || null, rows.some((r) => r.match_id === focus));
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const review = useMutation({
    mutationFn: async (matchId: string) => {
      const { error: err } = await api.POST("/matching/{match_id}/review", {
        params: { path: { match_id: matchId } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      for (const key of ["auto-confirmed", "suggestions", "late-bills", "schedules", "register"])
        qc.invalidateQueries({ queryKey: [key] });
    },
    onError: (e: Error) => setError(e.message),
  });
  return (
    <details className="mt-3 border-t border-border pt-3" open={focus !== null || undefined}>
      <summary className="cursor-pointer font-medium">
        Confirmed automatically <Badge>{rows.length}</Badge>
      </summary>
      <p className="my-2 text-xs text-muted-foreground">
        The last 7 days, by each schedule's rule.
      </p>
      <ul className="divide-y divide-border">
        {rows.map((r) => (
          <li
            key={r.match_id}
            id={attentionCardId(r.match_id)}
            className={`flex flex-wrap items-center justify-between gap-2 py-2 text-sm ${r.match_id === focus ? linkedCardClass : ""}`}
          >
            <div className="min-w-0 break-words">
              <p className="font-medium">{r.label}</p>
              <p className="text-xs text-muted-foreground">
                {r.account_name} · {formatMoney(r.posted_amount)} on {formatDate(r.posted_date)} ·{" "}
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
        ))}
      </ul>
      {error && <ErrorText>{error}</ErrorText>}
    </details>
  );
}

/** A review link (#719) forwards to the account's register before the card
 * reads anything; every other visit renders the card. */
export default function NeedsAttention() {
  const [params] = useSearchParams();
  const forward = reviewRedirect(params);
  return forward ? <Navigate replace to={forward} /> : <AttentionCard />;
}

function AttentionCard() {
  const [account, setAccount] = useState("");
  const [sort, setSort] = useState<Sort>("oldest");
  // A link from the needs_attention tool opens its group and card (#719).
  const target = useAttentionTarget();
  const [expanded, setExpanded] = useState<Kind | null>(
    () => groups.find((g) => g.kind === target.group)?.kind ?? null,
  );
  const counts = useQuery({
    queryKey: ["suggestions", "counts", account],
    queryFn: async () => {
      const { data, error } = await api.GET("/suggestions/counts", {
        params: { query: { ...(account ? { account } : {}) } },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
  });
  const late = useQuery({
    queryKey: ["late-bills"],
    queryFn: async () => {
      const { data, error } = await api.GET("/matching/unmatched", {
        params: { query: { direction: "expected" } },
      });
      if (error) throw new Error(errorDetail(error));
      return (data ?? []).filter((b) => b.aging_days > 0 && !b.has_proposed_match);
    },
  });
  const review = useQuery({
    queryKey: ["needs-review", "summary"],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/review-summary");
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
  });
  const accounts = useQuery({
    queryKey: ["accounts", "attention"],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts", {
        params: { query: { include_hidden: true, include_closed: true } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const autoConfirmed = useQuery({
    queryKey: ["auto-confirmed", account],
    queryFn: async () => {
      const { data, error } = await api.GET("/matching/auto-confirmed", {
        params: { query: { ...(account ? { account } : {}) } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const queries = [counts, late, review, accounts];
  const loading = queries.some((q) => q.isPending);
  const failed = queries.some((q) => q.isError);
  const bills = (late.data ?? []).filter((b) => !account || b.account_id === account);
  const reviewAccounts = (review.data?.accounts ?? []).filter(
    (a) => !account || a.account_id === account,
  );
  // One account's counts when the card is filtered to it, else the totals.
  const reviewCounts = account ? reviewAccounts[0] : review.data;
  const reviewTotal = reviewCounts?.total ?? 0;
  const proposals = account
    ? (reviewAccounts[0]?.agent_pending ?? 0)
    : (review.data?.agent_pending ?? 0);
  const linkedBill = target.group === "late_bills" ? target.card : null;
  useScrollToCard(linkedBill, bills.some((b) => b.transaction_id === linkedBill));
  const allClear =
    !loading && !failed && counts.data?.total === 0 && !bills.length && !reviewTotal && !proposals;

  return (
    <Card className="min-w-0">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <CardTitle className="mb-1">Needs attention</CardTitle>
          <p className="text-sm text-muted-foreground">What Purser needs you to decide.</p>
        </div>
        <Link to="/schedules" className="text-sm text-primary underline">
          Manage scheduled transactions
        </Link>
      </div>
      <div className="my-4 flex flex-wrap gap-3">
        <label className="flex min-w-0 flex-col gap-1 text-xs">
          Account
          <select
            className={selectClass}
            value={account}
            onChange={(e) => setAccount(e.target.value)}
          >
            <option value="">All accounts</option>
            {accounts.data?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-xs">
          Suggestion order
          <select
            className={selectClass}
            value={sort}
            onChange={(e) => setSort(e.target.value as Sort)}
          >
            <option value="oldest">Oldest first</option>
            <option value="confidence">Strongest first</option>
            <option value="difference">Largest difference first</option>
          </select>
        </label>
      </div>
      {loading && (
        <p role="status" className="text-sm">
          Checking attention items…
        </p>
      )}
      {failed && (
        <div role="alert" className="mb-4 rounded-lg border border-destructive p-3 text-sm">
          <p>Some attention items could not be checked. The results below may be incomplete.</p>
          {queries
            .filter((q) => q.error)
            .map((q, i) => (
              <p key={i}>{q.error!.message}</p>
            ))}
          <Button
            className="mt-2"
            variant="outline"
            onClick={() => queries.forEach((q) => q.refetch())}
          >
            Retry attention checks
          </Button>
        </div>
      )}
      {allClear && (
        <p role="status" className="text-sm">
          All clear.
        </p>
      )}
      {bills.length > 0 && (
        <section className="mb-4 rounded-lg border border-warning/40 p-3">
          <h3 className="font-medium">
            Scheduled transactions not seen <Badge variant="amber">{bills.length}</Badge>
          </h3>
          <p className="mt-1 text-xs text-muted-foreground">
            Past their date with no bank transaction yet. Check the account before acting.
          </p>
          <ul className="mt-3 divide-y divide-border">
            {bills.map((b) => (
              <li
                key={b.transaction_id}
                id={attentionCardId(b.transaction_id)}
                className={`flex flex-wrap items-center justify-between gap-2 py-2 text-sm ${b.transaction_id === linkedBill ? linkedCardClass : ""}`}
              >
                <div className="min-w-0 break-words">
                  <p className="font-medium">{b.description || b.payee || "Expected payment"}</p>
                  <p className="text-xs text-muted-foreground">
                    {b.account_name} ·{" "}
                    {b.amount_estimated ? <EstimatedAmount value={b.amount} /> : formatMoney(b.amount)} · expected{" "}
                    {formatDate(b.date)} · {b.aging_days}{" "}
                    days ago
                  </p>
                  {(b.amount_estimated || b.date_estimated) && (
                    <Badge variant="amber">Estimate — verify details</Badge>
                  )}
                  {b.schedule_status === "paused" && <Badge>Scheduled transaction paused</Badge>}
                </div>
                <Link
                  className="text-primary underline"
                  to={
                    b.account_id
                      ? `/accounts/${b.account_id}?status=expected&start=${b.date}&end=${b.date}&transaction=${b.transaction_id}`
                      : "/schedules"
                  }
                >
                  Review expectation
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}
      <div className="divide-y divide-border">
        {groups
          .filter((g) => (counts.data?.[g.kind] ?? 0) > 0)
          .map((g) => (
            <section key={g.kind} className="py-3">
              <button
                className="flex w-full items-center justify-between gap-3 text-left"
                aria-expanded={expanded === g.kind}
                aria-controls={`attention-${g.kind}`}
                onClick={() => setExpanded(expanded === g.kind ? null : g.kind)}
              >
                <span>
                  <span className="font-medium">{g.title}</span>
                  <span className="mt-1 block text-xs text-muted-foreground">{g.help}</span>
                </span>
                <span className="flex shrink-0 gap-2">
                  <Badge>{counts.data![g.kind]}</Badge>
                  <span aria-hidden="true">{expanded === g.kind ? "−" : "+"}</span>
                </span>
              </button>
              {expanded === g.kind && (
                <div id={`attention-${g.kind}`}>
                  <Cards
                    kind={g.kind}
                    total={counts.data![g.kind]}
                    account={account}
                    sort={sort}
                    focus={target.group === g.kind ? target.card : null}
                  />
                </div>
              )}
            </section>
          ))}
      </div>
      {(autoConfirmed.data?.length ?? 0) > 0 && (
        <AutoConfirmed
          rows={autoConfirmed.data!}
          focus={target.group === "auto_confirmed" ? (target.card ?? "") : null}
        />
      )}
      {(reviewTotal > 0 || proposals > 0) && (
        <details className="mt-3 border-t border-border pt-3" open={target.group === "review" || undefined}>
          <summary className="cursor-pointer font-medium">
            Transactions that need review <Badge variant="amber">{reviewTotal}</Badge>
            {reviewCounts && reviewTotal > 0 && ` · ${reasonBreakdown(reviewCounts)}`}
            {proposals > 0 && ` · ${proposals} agent proposals`}
          </summary>
          <p className="my-2 text-xs text-muted-foreground">
            A bank-sync transaction with no category, or a reconciliation adjustment nobody has
            explained or accepted. Fix it in the account's register and it drops off this list. A
            transfer can count on both of its accounts.
          </p>
          <ul className="space-y-2">
            {reviewAccounts.map((a) => (
              <li key={a.account_id} className="flex flex-wrap justify-between gap-2 text-sm">
                <span>{a.name}</span>
                <span className="flex flex-wrap gap-3">
                  {a.total > 0 && (
                    <Link
                      className="text-primary underline"
                      to={`/accounts/${a.account_id}?needs_review=true`}
                    >
                      {a.total} to review
                    </Link>
                  )}
                  {a.total > 0 && (
                    <span className="text-muted-foreground">{reasonBreakdown(a)}</span>
                  )}
                  {a.agent_pending > 0 && (
                    <Link
                      className="text-primary underline"
                      to={`/accounts/${a.account_id}?status=pending`}
                    >
                      {a.agent_pending} proposals
                    </Link>
                  )}
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </Card>
  );
}
