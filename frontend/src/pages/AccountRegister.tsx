import { useEffect, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Plus, Search } from "lucide-react";
import { readRanges, writeRanges } from "../lib/accountChart";
import { api, errorDetail } from "../lib/api";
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
import { HoldingsCard } from "../components/HoldingsCard";
import { AccountHeader } from "../components/register/AccountHeader";
import { AddTransaction } from "../components/register/AddTransaction";
import { AccountReconciliation, MergePanel, useSplitEntries } from "../components/register/Merge";
import { RegisterTable } from "../components/register/RegisterTable";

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
    hint: "Pending and posted transactions, with the entries still waiting for the bank's row",
  },
  {
    value: "unmatched",
    label: "Unmatched",
    hint: "Entries made by hand that the bank has not shown yet: each settles when its bank row arrives",
  },
  {
    value: "upcoming",
    label: "Upcoming",
    hint: "Plans: scheduled transactions and entries dated ahead. Not in the balance yet",
  },
];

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
  const [adding, setAdding] = useState(false);
  // The merge panel (#1042): this account's waiting split entries and the
  // bank rows that settle them.
  const [merging, setMerging] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  // A brokerage account whose holdings are entered in Purser (#390) adds a Positions tab.
  const [tab, setTab] = useState<"register" | "positions">("register");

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

  const page = useQuery({
    queryKey: ["register", accountId, searchQ, status, start, end, offset, reviewOnly, showVoided],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: {
          query: {
            account: accountId!,
            status: STATUS_QUERY[status],
            with_category_provenance: true,
            limit: PAGE_SIZE,
            offset,
            ...(reviewOnly ? { needs_review: true } : {}),
            ...(showVoided ? { include_voided: true } : {}),
            ...(searchQ ? { q: searchQ } : {}),
            ...(start ? { start } : {}),
            ...(end ? { end } : {}),
          },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    enabled: !!accountId,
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
  const waitingHere = useSplitEntries(accountId ?? "", !!accountId && !!account.data?.connection_id);

  // Not on every change of the address: the chart's ranges live there too.
  const linkedTransaction = params.get("transaction");
  useEffect(() => {
    if (linkedTransaction && page.data)
      document.getElementById(`transaction-${linkedTransaction}`)?.scrollIntoView?.({ block: "center" });
  }, [linkedTransaction, page.data]);
  if (!accountId) return null;
  const currency = account.data?.currency;
  const total = page.data?.total ?? 0;
  const shown = page.data?.items.length ?? 0;
  const manualHoldings = account.data?.type === "brokerage" && account.data?.holdings_source === "manual";
  const canAdd = !!account.data && !account.data.closed_at && !account.data.is_virtual;
  const reviews = reviewCount.data ?? 0;
  // Merge… is offered while a split entry waits for this account's bank row
  // (#1042): one read of the account's waiting entries when it has a feed
  // (an account without one never has any), else what this page shows.
  const canMerge =
    merging ||
    !!waitingHere.data?.length ||
    !!page.data?.items.some((t) => t.split_entry === "waiting");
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
  // The entries no bank row fits (#1186, section K), listed in Unmatched.
  const reconcile = (waitingHere.data ?? []).find((g) => g.account_id === accountId || g.account === accountId);
  const filtered = !!searchQ || !!start || !!end || reviewOnly;

  return (
    <div className="space-y-6">
      <AccountHeader account={account.data} />
      {account.data && !account.data.is_virtual && (
        <BalanceCard
          account={account.data}
          // Both ranges live in the address (#1144), absent at the type's default.
          ranges={readRanges(params, account.data)}
          onRangesChange={(next) => setParams(writeRanges(params, next, account.data!), { replace: true })}
          onPickDate={(day, ahead) => {
            // A day on the chart opens that day in the register (#594): a day
            // ahead in Upcoming, where its plans are (#1144).
            setTab("register");
            if (ahead) chooseStatus("upcoming");
            else if (status === "upcoming") chooseStatus("all");
            setStart(day);
            setEnd(day);
            filterChanged();
          }}
        />
      )}
      {(account.data?.type === "property" || account.data?.type === "loan") && (
        <AssetPanel account={account.data} />
      )}
      {account.data?.type === "brokerage" && (
        <HoldingsCard
          accountId={account.data.id}
          currency={account.data.currency}
          onEditPositions={manualHoldings ? () => setTab("positions") : undefined}
        />
      )}

      {manualHoldings && (
        <div className="flex gap-1 border-b border-border" role="tablist">
          {(
            [
              ["register", "Register"],
              ["positions", "Positions"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              role="tab"
              aria-selected={tab === key}
              className={cn(
                "-mb-px border-b-2 border-transparent px-3 py-2 text-sm font-medium text-muted-foreground hover:text-foreground",
                tab === key && "border-primary text-foreground",
              )}
              onClick={() => setTab(key)}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      {manualHoldings && tab === "positions" ? (
        <PositionsPanel accountId={accountId} currency={account.data?.currency} />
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
                  placeholder="Search payee, description, memo…"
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
            <div role="group" aria-label="Dates" className="flex items-center gap-1">
              <Input
                type="date"
                className="w-36"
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
                className="w-36"
                aria-label="End date"
                value={end}
                onChange={(e) => {
                  setEnd(e.target.value);
                  filterChanged();
                }}
              />
            </div>
            <Explainer name="Needs review" body="A bank-sync row with no category, or a reconciliation adjustment nobody has explained or accepted.">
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
              body="Rows you voided: a duplicate or an information-only row the bank sent. They count zero."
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
            {canMerge && (
              <Hint text="Settle split entries waiting on this account with its bank rows: the rows become their record">
                <Button
                  type="button"
                  variant="outline"
                  aria-expanded={merging}
                  onClick={() => {
                    setMerging((v) => !v);
                    setSaved(null);
                  }}
                >
                  Merge…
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
              onDone={(waiting, ahead) => {
                setAdding(false);
                setSaved(
                  waiting
                    ? `Saved. It is tagged “Manual entry” and stays out of the balance until the bank's row settles it.${
                        ahead && view !== "upcoming" ? " Dated ahead, it is listed under Upcoming until its date." : ""
                      }`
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
                    `Merged. The bank ${(result.rows ?? []).length === 1 ? "row is" : "rows are"} now the record of ${result.entries.length} split ${result.entries.length === 1 ? "entry" : "entries"}.`,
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
          <QueryState
            query={page}
            what="transactions"
            empty={
              <p className="px-4 py-6 text-sm text-muted-foreground sm:px-6">
                {view === "unmatched" && !filtered
                  ? "Nothing is waiting for the bank on this account."
                  : view === "upcoming" && !filtered
                    ? "Nothing is planned on this account."
                    : "No transactions match."}
                {page.data?.did_you_mean && (
                  <>
                    {" "}
                    Did you mean{" "}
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
            }
            isEmpty={(data) => data.items.length === 0}
          >
            {(data) => (
              <RegisterTable
                items={data.items}
                accountPath={account.data?.path ?? ""}
                editing={params.get("edit") === "1" ? linkedTransaction : null}
                currency={currency}
                brokerageFeed={account.data?.type === "brokerage" && account.data?.holdings_source === "feed"}
                noFeed={!!account.data && !account.data.connection_id}
              />
            )}
          </QueryState>
          <div className="flex flex-wrap items-center justify-between gap-2.5 border-t border-border px-4 py-3 text-[13px] text-muted-foreground sm:px-6">
            <span>
              {total === 0
                ? "0 transactions"
                : `Showing ${offset + 1} to ${offset + shown} of ${total} transaction${total === 1 ? "" : "s"}`}
            </span>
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
                disabled={offset + PAGE_SIZE >= total}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                Next
              </Button>
            </span>
          </div>
        </Card>
      )}
    </div>
  );
}
