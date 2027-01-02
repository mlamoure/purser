import { useEffect, useState } from "react";
import { Check } from "lucide-react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { useAgentPageFilters } from "../agent-ui/AgentProvider";
import { levelOf, resolveType, useAttentionSummary, type AttentionType, type LevelKey } from "../lib/attention";
import { accountNamesQuery } from "../lib/names";
import { inventoryQuery } from "./settings/FeedStatus";
import { useFormatTimestamp } from "../lib/clock";
import { cn } from "../lib/utils";
import { Badge, Button, ErrorText } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { Explainer } from "../components/Tooltip";
import {
  attentionInventoryQuery, AutoConfirmedList, BankConnectionsList, BodyState, bodyOf, ClosedTargetRulesList, closedRuleTarget,
  DismissAll, LateBillsList, ProblemMarker, ReviewAccountLinks, reviewAccounts,
  StalePricesList, SuggestionCards, UncategorizedOther, useAutoConfirmed, useBankLogins,
  useClosedTargetRules, useLateBills, useReviewSummary, useStalePrices, useUnmatchedEntries,
  type Sort,
} from "../components/AttentionTypes";
import { AttentionColumnHeadings, AttentionRows } from "../components/AttentionRow";
import { UncategorizedAttention, type ReviewRow } from "../components/UncategorizedAttention";
import { listedForAttention, SplitEntriesList, useSplitEntries } from "../components/register/Merge";
import { LateTransfers } from "../components/LateTransfers";

const selectClass = "h-9 min-w-0 max-w-full rounded-md border border-border bg-card px-2 text-sm";
const tabs = [
  { key: "needs", title: "Needs attention", why: "Why it is here", date: "Date" },
  { key: "recommendations", title: "Recommendations", why: "Suggestion", date: "Next date" },
  { key: "done", title: "Done for you", why: "How it matched", date: "Date" },
] as const;
type Tab = typeof tabs[number]["key"];
const noFiledRows = new Map<string, ReviewRow>();
const tabOf = (level: LevelKey): Tab =>
  level === "recommended" ? "recommendations" : level === "done" ? "done" : "needs";

export default function NeedsAttentionPage() {
  const [params, setParams] = useSearchParams();
  const [account, setAccount] = useState("");
  const [sort, setSort] = useState<Sort>("oldest");
  const [visited, setVisited] = useState<Set<string>>(() => new Set());
  const [open, setOpen] = useState<string | null>(params.get("card"));
  const [filedByAccount, setFiledByAccount] = useState<Map<string, ReadonlyMap<string, ReviewRow>>>(() => new Map());
  const filed = filedByAccount.get(account) ?? noFiledRows;
  const fileRow = (key: string, row: ReviewRow) => setFiledByAccount((old) =>
    new Map(old).set(account, new Map(old.get(account)).set(key, row)));
  useAgentPageFilters(account ? { account } : {});
  const summary = useAttentionSummary(account);
  const accounts = useQuery(accountNamesQuery);
  const typeParam = params.get("type");
  const selected = resolveType(summary.data, typeParam);
  const requested = params.get("tab");
  const tab = selected ? tabOf(selected.level) : requested === "done" || requested === "recommendations" ? requested : "needs";
  const card = params.get("card");
  const select = (key: Tab) => {
    setOpen(null);
    setParams(key === "needs" ? {} : { tab: key });
    document.getElementById(`attention-tab-${key}`)?.focus();
  };
  useEffect(() => {
    if (selected) {
      setOpen(card);
      // The heading can arrive after the types read. The line handles its
      // own scroll once its rows have arrived.
      if (!card) document.getElementById(`attention-type-${selected.key}`)?.scrollIntoView?.({ block: "nearest" });
    }
  }, [selected?.key, card]);

  useEffect(() => {
    if (!summary.data || summary.isPlaceholderData || !typeParam || selected?.key === typeParam) return;
    setParams((current) => {
      if (selected) current.set("type", selected.key);
      else {
        current.delete("type");
        current.delete("card");
      }
      return current;
    }, { replace: true });
  }, [summary.data, summary.isPlaceholderData, typeParam, selected?.key, setParams]);

  const types = summary.data?.types ?? [];
  const waiting = summary.data?.counted;
  const counts = {
    needs: waiting ?? 0,
    recommendations: summary.data ? levelOf(summary.data, "recommended")?.count ?? 0 : 0,
    done: summary.data ? levelOf(summary.data, "done")?.count ?? 0 : 0,
  };
  const keyOf = (type: AttentionType) => `${account}/${type.key}`;
  useEffect(() => {
    if (summary.isPlaceholderData) return;
    const next = types.filter((t) => tabOf(t.level) === tab && (t.count > 0 || t.key === selected?.key));
    if (next.some((t) => !visited.has(keyOf(t))))
      setVisited((old) => new Set([...old, ...next.map(keyOf)]));
  }, [summary.data, summary.isPlaceholderData, tab, account, visited, selected?.key]);
  const visible = types.filter((t) =>
    visited.has(keyOf(t)) || (tabOf(t.level) === tab && (t.count > 0 || t.key === selected?.key)),
  );
  const suggestionOrder = visible.some((t) => tabOf(t.level) === tab && bodyOf(t) === "suggestions");
  const bankInventory = useQuery({ ...inventoryQuery, enabled: false });
  const selectedAccount = accounts.data?.find((a) => a.id === account);
  const attentionInventory = useQuery({ ...attentionInventoryQuery, enabled: false });
  const latest = (attentionInventory.data ?? bankInventory.data)?.flatMap((c) =>
    c.last_sync_at && (!account || c.connection_id === selectedAccount?.connection_id) ? [c.last_sync_at] : [],
  ).sort().at(-1);

  return (
    <AttentionRows.Provider value={{ open, setOpen }}>
      <div className="space-y-4">
        <PageHeader
          title="Needs attention"
          subtitle={waiting === undefined ? undefined : waiting ? `${waiting} waiting for you` : "Nothing waiting"}
          actions={<Link to="/schedules" className="font-medium text-primary hover:underline">Bills &amp; income</Link>}
        />
        <div className="flex flex-wrap items-end justify-between gap-2 border-b border-border">
          <div role="tablist" aria-label="Needs attention views" className="flex flex-wrap gap-x-1 sm:gap-x-3"
            onKeyDown={(e) => {
              const i = tabs.findIndex((item) => item.key === tab);
              const index = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 :
                e.key === "ArrowRight" ? (i + 1) % tabs.length :
                e.key === "ArrowLeft" ? (i + tabs.length - 1) % tabs.length : null;
              if (index === null) return;
              e.preventDefault();
              const next = tabs[index].key;
              select(next);
            }}>
            {tabs.map(({ key, title }) => (
              <button
                key={key} type="button" id={`attention-tab-${key}`} role="tab"
                aria-label={counts[key] > 0 ? `${title} ${counts[key]}` : title}
                aria-selected={tab === key} aria-controls={`attention-panel-${key}`}
                tabIndex={tab === key ? 0 : -1}
                className={cn("flex gap-1.5 border-b-2 px-2 py-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                  tab === key ? "border-primary font-semibold text-primary" : "border-transparent text-muted-foreground")}
                onClick={() => select(key)}
              >
                {title}{counts[key] > 0 && <Badge variant={key === "needs" ? "amber" : "default"}>{counts[key]}</Badge>}
              </button>
            ))}
          </div>
          <div className="flex flex-wrap gap-2 pb-1">
            <select aria-label="Account" className={selectClass} value={account}
              onChange={(e) => { setOpen(null); setAccount(e.target.value); }}>
              <option value="">All accounts</option>
              {accounts.data?.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
            </select>
            {suggestionOrder && (
              <select aria-label="Suggestion order" className={selectClass} value={sort}
                onChange={(e) => setSort(e.target.value as Sort)}>
                <option value="oldest">Oldest first</option>
                <option value="confidence">Strongest first</option>
                <option value="difference">Largest difference first</option>
              </select>
            )}
          </div>
        </div>
        {accounts.error && <ErrorText>{`Could not load the accounts: ${accounts.error.message}`}</ErrorText>}
        {summary.isPending && <p role="status" className="text-sm">Checking attention items…</p>}
        {summary.error && (
          <div role="alert" className="rounded-lg border border-destructive p-3 text-sm">
            <p>{`Needs attention could not be checked: ${summary.error.message}`}</p>
            <Button className="mt-2" variant="outline" onClick={() => void summary.refetch()}>Retry attention checks</Button>
          </div>
        )}
        {tabs.map(({ key, why, date }) => {
          const sections = visible.filter((type) => tabOf(type.level) === key);
          const onlyOlder = key === "needs" && waiting === 0 && filed.size === 0 && sections.length === 1 &&
            sections[0].key === "uncategorized" && sections[0].counted === 0;
          return (
            <div key={key} id={`attention-panel-${key}`} role="tabpanel"
              aria-labelledby={`attention-tab-${key}`} tabIndex={0} hidden={tab !== key} className="space-y-3">
              {key === "needs" && waiting === 0 && (
                <div className="mx-auto max-w-lg space-y-2 px-4 py-8 text-center">
                  <div className="mx-auto flex size-10 items-center justify-center rounded-full bg-success-soft text-success">
                    <Check size={20} aria-hidden="true" />
                  </div>
                  <p className="text-lg font-semibold" role="status">Nothing needs your attention</p>
                  {latest && <BankSync latest={latest} />}
                  {counts.recommendations > 0 && (
                    <button type="button" className="block w-full rounded-md border border-border bg-card px-3 py-2 text-sm hover:bg-muted"
                      onClick={() => select("recommendations")}>
                      {counts.recommendations} {counts.recommendations === 1 ? "recommendation" : "recommendations"}
                    </button>
                  )}
                  {counts.done > 0 && (
                    <button type="button" className="block w-full rounded-md border border-border bg-card px-3 py-2 text-sm hover:bg-muted"
                      onClick={() => select("done")}>
                      {counts.done} confirmed for you in the last 7 days
                    </button>
                  )}
                </div>
              )}
              {sections.length > 0 && !onlyOlder && <AttentionColumnHeadings why={why} date={date} />}
              {sections.map((type) => (
                <section key={keyOf(type)} id={`attention-type-${type.key}`} aria-label={type.title}
                  className={cn("min-w-0", !onlyOlder && "rounded-lg border border-border bg-card",
                    type.level === "problem" && "border-warning/40")}>
                  {!onlyOlder && <div className="flex flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2">
                    {type.level === "problem" && <ProblemMarker label="Problem" />}
                    <h2 className="text-sm font-semibold">{type.title}</h2>
                    <span className="text-sm tabular-nums text-muted-foreground">
                      {type.key === "uncategorized" ? type.counted : type.count}
                    </span>
                    {type.short_help && <span className="text-sm text-muted-foreground">{type.short_help}</span>}
                    <div className="ml-auto flex items-center gap-2" id={`attention-actions-${type.key}`}>
                      <DismissAll type={type} account={account} />
                      <Explainer name={type.title} body={type.help} clickToOpen>
                        <Button type="button" variant="ghost" size="sm" className="size-6 rounded-full border border-border p-0 text-muted-foreground" aria-label={`About ${type.title}`}>?</Button>
                      </Explainer>
                    </div>
                  </div>}
                  {type.key === "uncategorized" ? (
                    <UncategorizedAttention type={type} account={account} days={summary.data?.uncategorized_days ?? 0}
                      focus={selected?.key === type.key ? card : null} filed={filed} onFile={fileRow} />
                  ) : (
                    <TypeBody type={type} account={account}
                      connection={selectedAccount?.connection_id} accountPath={selectedAccount?.path} sort={sort}
                      focus={selected?.key === type.key ? card : null} />
                  )}
                </section>
              ))}
            </div>
          );
        })}
      </div>
    </AttentionRows.Provider>
  );
}

function BankSync({ latest }: { latest: string }) {
  const timestamp = useFormatTimestamp();
  return <p className="text-sm text-muted-foreground">Banks last synced {timestamp(latest)}</p>;
}

function TypeBody({ type, account, connection, accountPath, sort, focus }: {
  type: AttentionType; account: string; connection?: string | null;
  accountPath?: string; sort: Sort; focus: string | null;
}) {
  switch (bodyOf(type)) {
    case "late_bills": return <Bills account={account} focus={focus} />;
    case "unmatched_entries": return <Bills account={account} focus={focus} entries />;
    case "late_transfers": return <LateTransfers key={account} account={account} />;
    case "auto_confirmed": return <Confirmed account={account} focus={focus} />;
    case "reconciliation_adjustments": return <Adjustments account={account} />;
    case "bank_connections": return <BankConnections account={account} connection={connection} focus={focus} />;
    case "rules_to_closed_accounts": return <ClosedTargetRules accountPath={accountPath} focus={focus} />;
    case "split_entries": return <SplitEntries account={account} focus={focus} />;
    case "uncategorized_other": return <OtherUncategorized account={account} />;
    case "stale_prices": return <StalePrices account={account} focus={focus} />;
    case "suggestions": return <SuggestionCards type={type} account={account} sort={sort} focus={focus} rows />;
    default: return null;
  }
}

function Bills({ account, focus, entries }: { account: string; focus: string | null; entries?: boolean }) {
  const late = useLateBills();
  const unmatched = useUnmatchedEntries();
  return (
    <BodyState query={entries ? unmatched : late} what={entries ? "unmatched entries" : "late bills"}>
      {(all) => <LateBillsList bills={all.filter((b) => !account || b.account_id === account)} focus={focus} entries={entries} />}
    </BodyState>
  );
}
function Confirmed({ account, focus }: { account: string; focus: string | null }) {
  const auto = useAutoConfirmed(account);
  return <BodyState query={auto} what="what was confirmed automatically">{(rows) => <AutoConfirmedList rows={rows} focus={focus} />}</BodyState>;
}
function Adjustments({ account }: { account: string }) {
  const review = useReviewSummary(account);
  return <BodyState query={review} what="the accounts">
    {(data) => <ReviewAccountLinks rows={reviewAccounts(data, "reconciliation_adjustments", account)} type="reconciliation_adjustments" />}
  </BodyState>;
}
function BankConnections({ account, connection, focus }: { account: string; connection?: string | null; focus: string | null }) {
  const read = useBankLogins(true);
  return <BodyState query={read} what="the bank connections">
    {(rows) => <BankConnectionsList logins={account ? rows.filter((row) => row.account ? row.account === account : row.connection === connection) : rows} focus={focus} />}
  </BodyState>;
}
function ClosedTargetRules({ accountPath, focus }: { accountPath?: string; focus: string | null }) {
  const read = useClosedTargetRules();
  return <BodyState query={read} what="the rules">
    {(rows) => <ClosedTargetRulesList rules={rows.filter((r) => !accountPath || closedRuleTarget(r) === accountPath)} focus={focus} rows />}
  </BodyState>;
}
function SplitEntries({ account, focus }: { account: string; focus: string | null }) {
  const read = useSplitEntries(account);
  return <BodyState query={read} what="the split entries">
    {(rows) => <SplitEntriesList groups={listedForAttention(rows)} focus={focus} />}
  </BodyState>;
}
function OtherUncategorized({ account }: { account: string }) {
  const review = useReviewSummary(account);
  return <BodyState query={review} what="the transactions">
    {(data) => <UncategorizedOther other={data.uncategorized_other} account={account} scoped={!account || data.account_id === account} />}
  </BodyState>;
}
function StalePrices({ account, focus }: { account: string; focus: string | null }) {
  const read = useStalePrices(account);
  return <BodyState query={read} what="the holdings">
    {(rows) => <StalePricesList accounts={rows} focus={focus} />}
  </BodyState>;
}
