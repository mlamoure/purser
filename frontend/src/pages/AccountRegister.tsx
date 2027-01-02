import { useAgentPageFilters } from "../agent-ui/AgentProvider";
import { useEffect, useRef, useState, type MouseEvent } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Plus, Search, X } from "lucide-react";
import { FORECAST_OPTIONS, forecastDays, readRanges, rememberForecast, writeRanges } from "../lib/accountChart";
import { api, errorDetail } from "../lib/api";
import { useLedgerToday } from "../lib/clock";
import { loanPayoffQuery, loanTermsQuery } from "../lib/loanQueries";
import { keepWhileSorting, nextOrder, orderQuery, readOrder, writeOrder } from "../lib/registerSort";
import { STATUS_QUERY, statusFromParam, statusToParam, type RegisterStatus } from "../lib/registerViews";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { cn } from "../lib/utils";
import { Explainer, Hint } from "../components/Tooltip";
import { Button, Card, ErrorText, Input } from "../components/ui";
import { QueryState } from "../components/QueryState";
import { Segmented } from "../components/Segmented";
import { SearchHelp } from "../components/SearchHelp";
import PositionsPanel from "./Positions";
import { AssetPanel } from "../components/AssetPanel";
import { BalanceCard } from "../components/BalanceCard";
import { EquityCard } from "../components/EquityCard";
import { AccountHoldings, useHoldingsView } from "../components/HoldingsTable";
import { anchorColumns } from "../lib/holdingColumns";
import { AllocationTab } from "./investments/Allocation";
import { PerformanceTab } from "./investments/Performance";
import { TaxTab } from "./investments/Tax";
import { performanceFilters } from "../agent-ui/performanceAnchors";
import type { PerformanceView } from "../lib/performance";
import { EMPTY_WHAT_IF, LoanPayoffCard, useLoanWhatIf, type WhatIfInputs } from "../components/loans/LoanPayoffCard";
import { AccountHeader } from "../components/register/AccountHeader";
import { AddTransaction } from "../components/register/AddTransaction";
import { BalanceSummary, NotClearedTotal } from "../components/register/BalanceSummary";
import { AccountReconciliation, MergePanel, useSplitEntries } from "../components/register/Merge";
import { RegisterTable } from "../components/register/RegisterTable";
import { SelectButton, SelectionLine, useRowSelection } from "../components/register/Selection";

// The register's rows and the pieces it is built from live in
// components/register/ so the Transactions page (#825) shares them.
export { RegisterRow, SplitCell, categoryBody } from "../components/register/RegisterRow";

const PAGE_SIZE = 50;
// The search box queries once typing pauses this long, not per keystroke (#141).
const SEARCH_DEBOUNCE_MS = 250;

/** The register's three views (#1186, decision 229), as tabs: what each
 * lists is in lib/registerViews.ts. `hint` is the tab's tooltip. */
type View = "all" | "unmatched" | "upcoming";

const VIEWS: readonly { value: View; label: string; hint: string }[] = [
  {
    value: "all",
    label: "All activity",
    hint: "Recorded transactions and plans within the Forecast range",
  },
  {
    value: "unmatched",
    label: "Not cleared",
    hint: "Transactions still to clear on this account",
  },
  {
    value: "upcoming",
    label: "Upcoming",
    hint: "All plans and transactions dated ahead",
  },
];

type AccountTab = "holdings" | "performance" | "allocation" | "tax" | "register" | "positions";

/** All activity's secondary filter. */
const SHOWN = [
  { value: "all", label: "All" },
  { value: "pending", label: "Pending" },
  { value: "posted", label: "Posted" },
] as const;

/** The per-account register (issue #112, redesigned in #824): every
 * transaction the account has seen — SimpleFIN imports, hand entries, agent
 * proposals — with what fixes a row inline on it. A row that needs review
 * says why (decision 141), and `?needs_review=true` (the Overview's links)
 * opens only those rows. */
export default function AccountRegister() {
  const { accountId } = useParams<{ accountId: string }>();
  // One page per account: moving to another account starts its state afresh
  // (its tab, filters and editors).
  return <AccountPage key={accountId} />;
}

function AccountPage() {
  const { accountId } = useParams<{ accountId: string }>();
  const today = useLedgerToday();
  const [params, setParams] = useSearchParams();
  const [reviewOnly, setReviewOnly] = useState(params.get("needs_review") === "true");
  // Voided rows move nothing, so they are hidden unless asked for (#637).
  const [showVoided, setShowVoided] = useState(false);
  const [q, setQ] = useState("");
  const searchQ = useDebouncedValue(q, SEARCH_DEBOUNCE_MS);
  // The view, and All activity's Pending or Posted, as one value: read from
  // the address when the page opens and written back when it changes.
  const [status, setStatus] = useState<RegisterStatus>(statusFromParam(params.get("status")));
  const view: View = status === "unmatched" || status === "upcoming" ? status : "all";
  const [start, setStart] = useState(params.get("start") ?? "");
  const [end, setEnd] = useState(params.get("end") ?? "");
  const [offset, setOffset] = useState(0);
  const order = readOrder(params);
  const [adding, setAdding] = useState(false);
  // The merge panel (#1042): this account's waiting split entries and the
  // bank rows that settle them.
  const [merging, setMerging] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  // A brokerage account opens on its Holdings tab (#1343), beside the
  // Register; a link into the register (a transaction, a view, dates) opens
  // the Register. A hand-tracked account edits its positions from Holdings.
  const [tab, setTab] = useState<AccountTab>(() => {
    const asked = params.get("tab");
    if (asked === "positions" || asked === "register" || asked === "holdings" || asked === "performance"
      || asked === "allocation" || asked === "tax") return asked;
    return ["transaction", "status", "needs_review", "start", "end", "sort"].some((key) => params.has(key))
      ? "register" : "holdings";
  });

  const account = useQuery({
    queryKey: ["account", accountId],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}", {
        params: { path: { account_id: accountId! } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    enabled: !!accountId,
  });
  // A brokerage account's period is the Investments page's, remembered in
  // this browser; its custom dates, "as of" day and benchmarks last for the
  // visit, shared by its Holdings and Performance tabs (#1344).
  const [holdingsView, setHoldingsView] = useHoldingsView();
  const [perf, setPerf] = useState<Omit<PerformanceView, "period">>({ start: "", end: "", custom: false, benchmarks: null });
  const perfView: PerformanceView = { ...perf, period: holdingsView.period };
  const changePerf = (change: Partial<PerformanceView>) => {
    const { period, ...rest } = change;
    if (period) setHoldingsView({ period });
    setPerf((current) => ({ ...current, ...rest }));
  };
  // The editor and what-if belong to this visit to a loan's page.
  const loanPage = { accountId, termsOpen: false, whatIf: EMPTY_WHAT_IF };
  const [loanUi, setLoanUi] = useState(loanPage);
  if (loanUi.accountId !== accountId) setLoanUi(loanPage);
  const isLoan = account.data?.type === "loan" && !account.data.is_virtual;
  const loanTerms = useQuery({ ...loanTermsQuery(accountId ?? ""), enabled: isLoan });
  const hasLoanTerms = isLoan && loanTerms.data != null;
  const payoff = useQuery({
    ...loanPayoffQuery(accountId ?? "", today),
    enabled: hasLoanTerms,
  });
  const whatIf = useLoanWhatIf(
    payoff.data,
    payoff.isSuccess && payoff.fetchStatus === "idle" ? payoff.dataUpdatedAt : null,
    payoff.isError,
    loanUi.accountId === accountId ? loanUi.whatIf : EMPTY_WHAT_IF,
  );
  const setTermsOpen = (termsOpen: boolean) => setLoanUi((state) =>
    state.accountId === accountId ? { ...state, termsOpen } : state,
  );
  const setWhatIf = (whatIf: WhatIfInputs) => setLoanUi((state) => ({ ...state, whatIf }));
  useEffect(() => {
    if (loanTerms.data === null) {
      setLoanUi((state) => state.whatIf === EMPTY_WHAT_IF ? state : { ...state, whatIf: EMPTY_WHAT_IF });
    }
  }, [loanTerms.data]);

  const registerEnd = (status === "pending" || status === "posted") && (!end || end > today)
    ? today
    : end;
  const agentFilters = {
    status,
    ...(reviewOnly ? { needs_review: true } : {}),
    ...(showVoided ? { include_voided: true } : {}),
    ...(searchQ ? { q: searchQ } : {}),
    ...(start ? { start } : {}),
    ...(registerEnd ? { end: registerEnd } : {}),
    ...orderQuery(order),
  };
  const brokerage = account.data?.type === "brokerage";
  const ranges = account.data ? readRanges(params, account.data) : undefined;
  const days = ranges ? forecastDays(ranges.forecast) : undefined;
  const activity = status === "all" && account.data?.is_virtual !== true;
  const dateActivity = activity && order.sort === "date";
  const splitDateActivity = dateActivity && order.direction === "desc";
  const oldestFirstActivity = dateActivity && !splitDateActivity;
  // The Tax tab is on a taxable account only (S8); its year is in the address.
  const taxable = brokerage && account.data?.tax_treatment === "taxable";
  const taxYear = Number(params.get("year")) || undefined;
  const shownTab = brokerage ? (tab === "tax" && !taxable ? "holdings" : tab) : "register";
  useAgentPageFilters(shownTab === "tax"
    ? { tab: shownTab, ...(taxYear ? { year: String(taxYear) } : {}) }
    : shownTab === "performance" || shownTab === "holdings" || shownTab === "allocation"
    ? performanceFilters({ view: perfView, columns: shownTab === "holdings" ? anchorColumns(holdingsView.columns) : undefined, extra: { tab: shownTab } })
    : { ...agentFilters, ...(offset ? { offset } : {}), ...(shownTab !== "register" ? { tab: shownTab } : {}) });
  // The rows this view lists, whatever the page: the list, its count and
  // Select All's total (#1590) all ask for exactly these.
  const filters = {
    account: accountId!,
    ...(activity ? {} : { status: STATUS_QUERY[status] }),
    ...(reviewOnly ? { needs_review: true } : {}),
    ...(showVoided ? { include_voided: true } : {}),
    ...(searchQ ? { q: searchQ } : {}),
    ...(start ? { start } : {}),
    ...(registerEnd ? { end: registerEnd } : {}),
  };
  const selection = useRowSelection({
    ...filters,
    ...(activity ? { register_view: "activity", forecast_days: days } as const : {}),
  });
  const pageFilters = {
    ...filters,
    register_view: activity ? "activity" as const : "annotated" as const,
    ...(splitDateActivity ? { register_section: "history" as const } : activity ? { forecast_days: days } : {}),
  };
  const listKey = ["register", accountId, filters, offset, order];
  const keepSortedPage = keepWhileSorting(listKey);
  const page = useQuery({
    queryKey: [...listKey, splitDateActivity ? null : days],
    placeholderData: (last, previous) => keepSortedPage(
      last, previous && { queryKey: previous.queryKey.slice(0, -1) },
    ),
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: {
          query: {
            ...pageFilters,
            ...orderQuery(order),
            limit: PAGE_SIZE,
            offset,
            // The rows come without the count, which on a long history costs
            // more than the page itself (#1434); `registerTotal` reads it
            // beside them.
            include_total: oldestFirstActivity,
          },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    enabled: !!accountId && (!activity || splitDateActivity || days !== undefined),
  });
  const ahead = useQuery({
    queryKey: ["register", accountId, "ahead", filters, days],
    enabled: !!accountId && splitDateActivity && shownTab === "register" && days !== undefined,
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: { query: { ...filters, register_view: "activity", register_section: "ahead", forecast_days: days } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  // The page's "of N": the same filters, counted, read beside the rows so
  // they never wait for it (#1434).
  const registerTotal = useQuery({
    queryKey: ["register", accountId, "total", pageFilters],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: {
          query: { ...pageFilters, limit: 1 },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data?.total ?? 0;
    },
    enabled: !!accountId && !oldestFirstActivity && (!activity || splitDateActivity || days !== undefined),
  });
  // The "Needs review" toggle's count: this account's rows that need review,
  // by the same predicate as the filter (one row asked for, the total read).
  const reviewCount = useQuery({
    queryKey: ["register", accountId, "review-count"],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: { query: { account: accountId!, status: ["pending", "posted"], needs_review: true, limit: 1 } },
      });
      if (error) throw new Error(errorDetail(error));
      return data?.total ?? 0;
    },
    enabled: !!accountId,
  });
  const waitingHere = useSplitEntries(accountId ?? "", !!accountId && !!account.data?.feed_provider);

  // A saved link can name an older revision, or a row outside the page.
  const linkedTransaction = params.get("transaction");
  const inList = (id: string | null | undefined) => !!page.data?.items.some((row) => row.id === id)
    || (splitDateActivity && !!ahead.data?.items.some((row) => row.id === id));
  const hasLinkedRow = inList(linkedTransaction);
  const linked = useQuery({
    queryKey: ["register", accountId, "linked-transaction", linkedTransaction],
    enabled: !!accountId && !!linkedTransaction && !!page.data && (!splitDateActivity || ahead.isFetched) && !hasLinkedRow,
    retry: false,
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/{tx_id}", {
        params: { path: { tx_id: linkedTransaction! }, query: { account: accountId!, register_view: "annotated" } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const targetId = hasLinkedRow ? linkedTransaction : linked.data?.id;
  const linkedLeg = linked.data?.postings.find((posting) => posting.account_id === accountId);
  const linkedRow = linkedLeg && !inList(targetId)
    ? linked.data
    : undefined;
  const movedLeg = !linkedLeg
    ? linked.data?.postings.find((posting) => posting.account_path === linked.data?.account_path)
    : undefined;
  const scrolledLink = useRef<string | null>(null);
  useEffect(() => {
    if (!linkedTransaction) {
      scrolledLink.current = null;
      return;
    }
    if (!targetId || scrolledLink.current === linkedTransaction) return;
    const row = document.getElementById(`transaction-${targetId}`);
    if (row) {
      row.scrollIntoView?.({ block: "center" });
      if (!splitDateActivity || ahead.isFetched) scrolledLink.current = linkedTransaction;
    }
  }, [linkedTransaction, targetId, page.data, ahead.data, ahead.isFetched, splitDateActivity]);
  if (!accountId) return null;
  const currency = account.data?.currency;
  const snapshot = account.data?.bank_snapshot;
  const figures = snapshot?.comparison ?? snapshot?.register_balance;
  const manualBalance = account.data?.today_balance;
  // No bank feed fills the account: its marks are the person's own, there is
  // no balance to compare and nothing to wait for (#1665, decision 461).
  const noFeed = !!account.data && !account.data.feed_provider;
  const showBalanceSummary = (figures != null && !noFeed) || manualBalance != null;
  const total = oldestFirstActivity ? page.data?.total ?? undefined : registerTotal.data;
  const shown = page.data?.items.length ?? 0;
  // The independent reads can straddle a commit that recorded a planned row.
  // Keep the history copy when both snapshots name it.
  const historyIds = new Set(page.data?.items.map((row) => row.id));
  const aheadRows = splitDateActivity
    ? ahead.data?.items.filter((row) => !historyIds.has(row.id)) ?? []
    : [];
  const manualHoldings = account.data?.type === "brokerage" && account.data?.holdings_source === "manual";
  const positionsOpen = manualHoldings && shownTab === "positions";
  const holdingsOpen = brokerage && (shownTab === "holdings" || (shownTab === "positions" && !manualHoldings));
  const performanceOpen = brokerage && shownTab === "performance";
  const allocationOpen = brokerage && shownTab === "allocation";
  const taxOpen = taxable && shownTab === "tax";
  const canAdd = !!account.data && !account.data.closed_at && !account.data.is_virtual;
  const reviews = reviewCount.data ?? 0;
  // Merge… is offered while a split entry waits for this account's bank row
  // (#1042): one read of the account's waiting entries when it has a feed
  // (an account without one never has any), else what this page shows.
  const canMerge =
    merging ||
    !!waitingHere.data?.length ||
    !!page.data?.items.some((t) => t.split_entry === "waiting");
  // A tab the person chooses is written to the address, so a reload or a
  // shared link opens it.
  const chooseTab = (next: AccountTab) => {
    setTab(next);
    setParams(
      (current) => {
        const address = new URLSearchParams(current);
        address.set("tab", next);
        if (next !== "tax") address.delete("year");
        return address;
      },
      { replace: true },
    );
  };
  const filterChanged = () => {
    setOffset(0);
    setSaved(null);
  };
  const chooseStatus = (next: RegisterStatus) => {
    setStatus(next);
    setParams(
      (current) => {
        const address = new URLSearchParams(current);
        const value = statusToParam(next);
        if (value) address.set("status", value);
        else address.delete("status");
        return address;
      },
      { replace: true },
    );
    filterChanged();
  };
  const summaryLocation = new URLSearchParams(params);
  summaryLocation.set("status", "unmatched");
  for (const key of ["tab", "start", "end", "needs_review", "transaction", "edit"]) summaryLocation.delete(key);
  const openFromSummary = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    setTab("register");
    setStatus("unmatched");
    setStart("");
    setEnd("");
    setQ("");
    setReviewOnly(false);
    setShowVoided(false);
    filterChanged();
  };
  const openLoanMonth = (day: string) => {
    const [year, month] = day.split("-").map(Number);
    setTab("register");
    chooseStatus("all");
    setStart(day.slice(0, 7) + "-01");
    setEnd(new Date(Date.UTC(year, month, 0)).toISOString().slice(0, 10));
    setQ("");
    setReviewOnly(false);
    setShowVoided(false);
  };
  // The entries no bank row fits (#1186, section K), listed in Not cleared.
  const reconcile = (waitingHere.data ?? []).find((g) => g.account_id === accountId || g.account === accountId);
  const filtered = !!searchQ || !!start || !!end || reviewOnly || showVoided;
  const empty = (
    <p className="px-4 py-6 text-sm text-muted-foreground sm:px-6">
      {view === "unmatched" && !filtered
        ? noFeed && figures ? "Everything on this account is cleared." : "Nothing is waiting for the bank on this account."
        : view === "upcoming" && !filtered
          ? "Nothing is planned on this account."
          : "No transactions match."}
      {page.data?.did_you_mean && (
        <>
          {" "}Did you mean{" "}
          <button
            type="button"
            className="font-medium text-primary underline"
            onClick={() => {
              setQ(page.data?.did_you_mean ?? "");
              setOffset(0);
            }}
          >
            {page.data.did_you_mean}
          </button>
          ?
        </>
      )}
    </p>
  );

  return (
    <div className="space-y-6">
      <AccountHeader
        key={isLoan ? accountId : undefined}
        account={account.data}
        balanceSummary={showBalanceSummary}
        loanTerms={isLoan ? {
          open: loanUi.termsOpen,
          onOpenChange: setTermsOpen,
          data: loanTerms.data,
          error: loanTerms.error,
          retry: () => void loanTerms.refetch(),
        } : undefined}
      />
      {snapshot && showBalanceSummary && (
        <BalanceSummary
          snapshot={snapshot}
          currency={currency ?? "USD"}
          card={account.data?.type === "credit_card"}
          creditLimit={account.data?.credit_limit}
          manualBalance={manualBalance}
          accountId={accountId}
          selected={view === "unmatched" && shownTab === "register"}
          href={`?${summaryLocation.toString()}`}
          onNavigate={openFromSummary}
        />
      )}
      {isLoan && <QueryState query={loanTerms} what="loan terms" />}
      {/* The Performance tab draws its own value chart (#1344). */}
      {account.data && ranges && !account.data.is_virtual && !hasLoanTerms && !performanceOpen && (!isLoan || loanTerms.data === null || loanTerms.isError) && (
        <BalanceCard
          account={account.data}
          // Both ranges live in the address (#1144), absent at the type's default.
          ranges={ranges}
          onRangesChange={(next) => setParams(writeRanges(params, next, account.data!), { replace: true })}
          // The register's date filter, whichever of the two sets it (#1902).
          dates={start || end ? { start, end } : null}
          onDatesChange={(dates) => {
            if (dates) {
              // Forecast days and history days both open in All activity.
              setTab("register");
              if (status !== "all") chooseStatus("all");
            }
            setStart(dates?.start ?? "");
            setEnd(dates?.end ?? "");
            filterChanged();
          }}
        />
      )}
      {(account.data?.type === "property" || account.data?.type === "loan") && (
        <AssetPanel
          account={account.data}
          hasLoanTerms={hasLoanTerms}
          payoff={hasLoanTerms ? whatIf.data ?? payoff.data : undefined}
          onEditTerms={isLoan && loanTerms.data !== undefined ? () => setTermsOpen(true) : undefined}
        />
      )}
      {hasLoanTerms && (
        <QueryState query={payoff} what="payoff" empty="Loan terms are unavailable." isEmpty={(data) => data == null}>
          {(data) => data && (
            <LoanPayoffCard
              payoff={whatIf.data ?? data}
              whatIf={whatIf}
              inputs={loanUi.whatIf}
              onInputsChange={setWhatIf}
              onPickMonth={openLoanMonth}
            />
          )}
        </QueryState>
      )}
      {account.data?.type === "property" && <EquityCard key={account.data.id} account={account.data} />}
      {brokerage && (
        <div className="flex flex-wrap gap-1 border-b border-border" role="tablist" aria-label="Account">
          {(
            [
              ["holdings", "Holdings"],
              ["performance", "Performance"],
              ["allocation", "Allocation"],
              ["tax", "Tax"],
              ["register", "Register"],
            ] as const
          ).filter(([key]) => key !== "tax" || taxable).map(([key, label]) => {
            const selected = key === "holdings"
              ? shownTab === "holdings" || shownTab === "positions"
              : shownTab === key;
            return (
              <button
                key={key}
                type="button"
                role="tab"
                id={`account-${key}-tab`}
                aria-controls="account-tab-panel"
                aria-selected={selected}
                className={cn(
                  "-mb-px border-b-2 border-transparent px-3 py-2 text-sm font-medium text-muted-foreground hover:text-foreground",
                  selected && "border-primary text-foreground",
                )}
                onClick={() => chooseTab(key)}
              >
                {label}
              </button>
            );
          })}
        </div>
      )}

      <div
        className="space-y-6"
        {...(brokerage
          ? { role: "tabpanel", id: "account-tab-panel", "aria-labelledby": `account-${shownTab === "positions" ? "holdings" : shownTab}-tab` }
          : {})}
      >
      {performanceOpen && account.data ? (
        <PerformanceTab scope={{ account: account.data.id }} view={perfView} onChange={changePerf}
          currency={account.data.currency} breakdowns={["holding", "asset_class"]}
          scopeName={account.data.name} onAllocation={() => chooseTab("allocation")} />
      ) : taxOpen && account.data ? (
        <TaxTab scope={{ account: account.data.id }} year={taxYear} currency={account.data.currency}
          onYear={(year) => setParams((current) => {
            const address = new URLSearchParams(current);
            address.set("year", String(year));
            return address;
          }, { replace: true })} />
      ) : allocationOpen && account.data ? (
        <AllocationTab scope={{ account: account.data.id }} view={perfView} onChange={changePerf}
          currency={account.data.currency} accountName={account.data.name} closed={!!account.data.closed_at} />
      ) : holdingsOpen && account.data ? (
        <AccountHoldings
          accountId={account.data.id}
          view={perfView}
          onChange={changePerf}
          onEditPositions={manualHoldings ? () => chooseTab("positions") : undefined}
          closed={!!account.data.closed_at}
        />
      ) : positionsOpen ? (
        <div className="space-y-3">
          <Button type="button" size="sm" variant="outline" onClick={() => chooseTab("holdings")}>
            Back to holdings
          </Button>
          <PositionsPanel accountId={accountId} currency={account.data?.currency} />
        </div>
      ) : (
        <Card role="region" aria-label="Transactions" className="p-0 sm:p-0">
          <div className="flex gap-1 border-b border-border px-2 sm:px-4" role="tablist" aria-label="View">
            {VIEWS.map((v) => (
              <Hint key={v.value} text={v.hint}>
                <button
                  type="button"
                  role="tab"
                  aria-selected={view === v.value}
                  className={cn(
                    "-mb-px border-b-2 border-transparent px-3 py-2.5 text-sm font-medium text-muted-foreground hover:text-foreground",
                    view === v.value && "border-primary text-foreground",
                  )}
                  onClick={() => {
                    if (view !== v.value) chooseStatus(v.value);
                  }}
                >
                  {v.label}
                  {v.value === "unmatched" && figures && (
                    <span className="ml-1.5 rounded-full bg-muted px-2 py-0.5 text-xs tabular-nums">
                      {" "}{figures.not_cleared_count}
                    </span>
                  )}
                </button>
              </Hint>
            ))}
          </div>
          <div className="flex flex-wrap items-center gap-2.5 border-b border-border px-4 py-3.5 sm:px-6">
            <div className="flex min-w-60 flex-[1_1_15rem] items-center gap-1">
              <div className="relative grow">
                <Search
                  aria-hidden="true"
                  className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground"
                />
                <Input
                  type="search"
                  aria-label="Search transactions"
                  placeholder="Search payee, bank text, memo…"
                  className="bg-background pl-8"
                  value={q}
                  onChange={(e) => {
                    setQ(e.target.value);
                    filterChanged();
                  }}
                />
              </div>
              <SearchHelp />
            </div>
            {view === "all" && (
              <Segmented
                label="Status"
                options={SHOWN}
                value={status as (typeof SHOWN)[number]["value"]}
                onChange={chooseStatus}
              />
            )}
            <div role="group" aria-label="Dates" className="flex max-w-full items-center gap-1">
              <Input
                type="date"
                className="w-36 min-w-0"
                aria-label="Start date"
                value={start}
                onChange={(e) => {
                  setStart(e.target.value);
                  filterChanged();
                }}
              />
              <span aria-hidden="true" className="text-muted-foreground">
                –
              </span>
              <Input
                type="date"
                className="w-36 min-w-0"
                aria-label="End date"
                value={end}
                onChange={(e) => {
                  setEnd(e.target.value);
                  filterChanged();
                }}
              />
              {(start || end) && (
                <Hint text="Clear dates" announced>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    aria-label="Clear dates"
                    className="w-8 shrink-0 px-0"
                    onClick={() => {
                      setStart("");
                      setEnd("");
                      filterChanged();
                    }}
                  >
                    <X aria-hidden="true" className="h-4 w-4" />
                  </Button>
                </Hint>
              )}
            </div>
            <Explainer name="Needs review" body="A bank transaction with no category, or a reconciliation adjustment nobody has explained or accepted.">
              <Button
                type="button"
                variant="outline"
                aria-pressed={reviewOnly}
                aria-label={reviews > 0 ? `Needs review, ${reviews} ${reviews === 1 ? "row" : "rows"}` : "Needs review"}
                className={cn(reviewOnly && "border-primary bg-primary/10")}
                onClick={() => {
                  setReviewOnly((v) => !v);
                  filterChanged();
                }}
              >
                Needs review
                {reviews > 0 && (
                  <span aria-hidden="true" className="rounded-full bg-warning-soft px-1.5 text-xs font-semibold text-warning">
                    {reviews}
                  </span>
                )}
              </Button>
            </Explainer>
            <Explainer
              name="Voided rows"
              body="Rows you voided: a duplicate or an information-only transaction the bank sent. They count zero."
            >
              <Button
                type="button"
                variant="outline"
                aria-pressed={showVoided}
                className={cn(showVoided && "border-primary bg-primary/10")}
                onClick={() => {
                  setShowVoided((v) => !v);
                  filterChanged();
                }}
              >
                Show voided
              </Button>
            </Explainer>
            <SelectButton selection={selection} />
            {activity && hasLoanTerms && account.data && !account.data.closed_at && ranges && (
              <div className="flex items-center gap-2">
                <span aria-hidden="true" className="text-xs text-muted-foreground">Forecast</span>
                <Segmented
                  label="Forecast"
                  options={FORECAST_OPTIONS}
                  value={ranges.forecast}
                  onChange={(forecast) => {
                    rememberForecast(account.data!, forecast);
                    setParams(writeRanges(params, { ...ranges, forecast }, account.data!), { replace: true });
                  }}
                />
              </div>
            )}
            {canMerge && (
              <Hint text="Match split entries waiting on this account to its bank transactions, which become their record">
                <Button
                  type="button"
                  variant="outline"
                  aria-expanded={merging}
                  onClick={() => {
                    setMerging((v) => !v);
                    setSaved(null);
                  }}
                >
                  Match…
                </Button>
              </Hint>
            )}
            {canAdd && (
              <Button
                type="button"
                aria-expanded={adding}
                onClick={() => {
                  setAdding((v) => !v);
                  setSaved(null);
                }}
              >
                <Plus aria-hidden="true" className="h-4 w-4" />
                Add transaction
              </Button>
            )}
          </div>
          {adding && account.data && (
            <AddTransaction
              account={account.data}
              onCancel={() => setAdding(false)}
              onDone={(waiting, ahead, transfer) => {
                setAdding(false);
                setSaved(
                  waiting && !ahead
                    ? transfer
                      ? "Saved. It stays out of the balance until it matches the bank's transaction."
                      : "Saved. It counts from its date and remains not cleared until it matches."
                    : "Saved.",
                );
              }}
            />
          )}
          {merging && (
            <div className="border-b border-border px-4 py-3 sm:px-6">
              <MergePanel
                account={accountId}
                currency={currency}
                onClose={() => setMerging(false)}
                onDone={(result) => {
                  setMerging(false);
                  setSaved(
                    `Matched. The bank ${(result.rows ?? []).length === 1 ? "transaction is" : "transactions are"} now the record of ${result.entries.length} split ${result.entries.length === 1 ? "entry" : "entries"}.`,
                  );
                }}
              />
            </div>
          )}
          {saved && (
            <p role="status" className="border-b border-border px-4 py-2 text-sm text-muted-foreground sm:px-6">
              {saved}
            </p>
          )}
          {account.error && (
            <div className="px-4 sm:px-6">
              <ErrorText>{account.error.message}</ErrorText>
            </div>
          )}
          {view === "unmatched" && reconcile && <AccountReconciliation group={reconcile} currency={currency} />}
          {view === "unmatched" && figures && !(noFeed && figures.not_cleared_count === 0) && (
            <p className="border-b border-border px-4 py-3 text-sm text-muted-foreground sm:px-6">
              {noFeed
                ? "In Purser and not marked cleared yet."
                : figures.not_cleared_count > figures.uncleared_count
                ? "In Purser today, still to clear. The online balance leaves out transactions pending at the bank."
                : "In Purser today, not yet seen by the online sync. Each one clears by itself when the bank's transaction arrives."}
            </p>
          )}
          {selection.on && <SelectionLine selection={selection} total={splitDateActivity ? undefined : total} />}
          {linkedRow && <p className="px-4 pt-3 text-sm text-muted-foreground">Linked transaction</p>}
          {splitDateActivity && <QueryState query={ahead} what="transactions ahead" />}
          <QueryState
            query={page}
            what="transactions"
            empty={empty}
            isEmpty={(data) => !dateActivity && data.items.length === 0 && !linkedRow}
          >
            {(data) => (
              <RegisterTable
                items={linkedRow ? [linkedRow, ...data.items] : data.items}
                ahead={splitDateActivity ? {
                  items: aheadRows,
                  register: ahead.data?.register,
                  scrollKey: JSON.stringify([filters, days]),
                } : undefined}
                orderedActivity={oldestFirstActivity && !page.isPlaceholderData ? data.register : undefined}
                oldestPageKey={oldestFirstActivity ? JSON.stringify([filters, offset, days]) : undefined}
                lastPage={!data.has_more}
                hideBalance={view === "upcoming"}
                showClearing={!!figures}
                accountPath={account.data?.path ?? ""}
                registerAccountId={accountId}
                agentFilters={agentFilters}
                editing={params.get("edit") === "1" ? targetId : null}
                currency={currency}
                brokerageFeed={account.data?.type === "brokerage" && account.data?.holdings_source === "feed"}
                noFeed={noFeed}
                selection={selection.on ? selection : undefined}
                outside={linkedRow?.id}
                sorting={{
                  order,
                  loading: page.isPlaceholderData,
                  by: (sort) => {
                    setOffset(0);
                    setParams(
                      (current) => {
                        const address = new URLSearchParams(current);
                        writeOrder(address, nextOrder(order, sort));
                        return address;
                      },
                      { replace: true },
                    );
                  },
                }}
              />
            )}
          </QueryState>
          {dateActivity && page.data?.items.length === 0 && !page.isPlaceholderData && !linkedRow &&
            (!splitDateActivity || ahead.data?.items.length === 0) && empty}
          {movedLeg && targetId && (
            <Link className="block px-4 py-2 text-sm text-primary underline"
              to={`/accounts/${movedLeg.account_id}?transaction=${targetId}${params.get("edit") === "1" ? "&edit=1" : ""}`}>
              Open transaction in its current account
            </Link>
          )}
          {view === "unmatched" && snapshot && (
            <NotClearedTotal snapshot={snapshot} currency={currency ?? "USD"} filtered={filtered} />
          )}
          <div className="flex flex-wrap items-center justify-between gap-2.5 border-t border-border px-4 py-3 text-[13px] text-muted-foreground sm:px-6">
            {splitDateActivity && aheadRows.length > 0 ? (
              <span className="flex flex-wrap gap-x-3">
                <span>{aheadRows.length} ahead</span>
                <span>History {shown ? `${offset + 1}–${offset + shown}${total === undefined ? "" : ` of ${total}`}` : total ?? 0}</span>
              </span>
            ) : <span>
              {shown === 0
                ? (linkedRow ? "0 transactions match the filters" : "0 transactions")
                : `Showing ${offset + 1} to ${offset + shown}${
                    total === undefined ? "" : ` of ${total} transaction${total === 1 ? "" : "s"}`
                  }`}
            </span>}
            <span className="flex gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              >
                Previous
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={!page.data?.has_more}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                Next
              </Button>
            </span>
          </div>
        </Card>
      )}
      </div>
    </div>
  );
}
