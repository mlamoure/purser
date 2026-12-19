import { useAgentPageFilters } from "../agent-ui/AgentProvider";
/* The Needs attention page (#750, decision 154): every type, filtered by
 * chips, with the account filter and the suggestion order. The Dashboard
 * card is its preview. `?type=<key>&card=<id>` (the links MCP
 * needs_attention hands out) selects the type and scrolls to the card; a key
 * from a link issued before #750 resolves through the summary's
 * `legacy_keys`. Titles, help lines, levels and counts are the summary's. */

import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import {
  clearLine,
  isQuiet,
  levelOf,
  resolveType,
  useAttentionSummary,
  type AttentionSummary,
  type AttentionType,
} from "../lib/attention";
import { cn } from "../lib/utils";
import { Button, Card, ErrorText } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import {
  AutoConfirmedList,
  BankConnectionsList,
  BodyState,
  bodyOf,
  DismissAll,
  LateBillsList,
  ProblemMarker,
  ReviewAccountLinks,
  reviewAccounts,
  StalePricesList,
  SuggestionCards,
  TypeHeading,
  UncategorizedCounts,
  UncategorizedOther,
  useAutoConfirmed,
  useBankLogins,
  useClosedTargetRules,
  ClosedTargetRulesList,
  useLateBills,
  useReviewSummary,
  useStalePrices,
  useUnmatchedEntries,
  type Sort,
} from "../components/AttentionTypes";
import { listedForAttention, SplitEntriesList, useSplitEntries } from "../components/register/Merge";

const selectClass = "h-9 min-w-0 max-w-full rounded-md border border-border bg-card px-2 text-sm";

export default function NeedsAttentionPage() {
  const [params, setParams] = useSearchParams();
  const [account, setAccount] = useState("");
  useAgentPageFilters(account ? { account } : {});
  const [sort, setSort] = useState<Sort>("oldest");
  const summary = useAttentionSummary(account);
  const typeParam = params.get("type");
  const card = params.get("card");
  const selected = resolveType(summary.data, typeParam);

  // A link with an old group key shows the type's own key once it resolves;
  // a key no type claims (an old `review` link) shows All.
  useEffect(() => {
    if (!summary.data || summary.isPlaceholderData || !typeParam) return;
    if (selected && typeParam !== selected.key)
      setParams(
        (p) => {
          p.set("type", selected.key);
          return p;
        },
        { replace: true },
      );
    else if (!selected) setParams({}, { replace: true });
  }, [summary.data, summary.isPlaceholderData, selected, typeParam, setParams]);

  const select = (key: string | null) => setParams(key ? { type: key } : {});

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
  // Both read the unmatched report: mounted together, they share one fetch.
  const late = useLateBills();
  const entries = useUnmatchedEntries();
  const review = useReviewSummary();
  const types = summary.data?.types ?? [];
  // A type stays on the page once shown for this account, so a card decided
  // here keeps its Undo when the counts refresh to zero.
  const [kept, setKept] = useState<{ account: string; keys: string[] }>({ account: "", keys: [] });
  const keptKeys = kept.account === account ? kept.keys : [];
  useEffect(() => {
    if (!summary.data || summary.isPlaceholderData) return;
    const live = summary.data.types.filter((t) => t.count > 0).map((t) => t.key);
    const base = kept.account === account ? kept.keys : [];
    if (kept.account !== account || live.some((k) => !base.includes(k)))
      setKept({ account, keys: [...new Set([...base, ...live])] });
  }, [summary.data, summary.isPlaceholderData, account, kept]);
  const shown = selected ? [selected] : types.filter((t) => t.count > 0 || keptKeys.includes(t.key));
  const autoShown = shown.some((t) => bodyOf(t) === "auto_confirmed");
  const auto = useAutoConfirmed(account, autoShown);
  const sorts = shown.some((t) => bodyOf(t) === "suggestions");
  const clear = summary.data && !selected ? clearLine(summary.data) : null;

  return (
    <div className="space-y-4">
      <PageHeader
        title="Needs attention"
        subtitle="Problems to check, decisions to make, and optional recommendations, by type."
        actions={
          <Link to="/schedules" className="font-medium text-primary hover:underline">
            Bills &amp; income
          </Link>
        }
      />

      {summary.data && (
        <TypeChips summary={summary.data} selected={selected?.key ?? null} onSelect={select} />
      )}

      <div className="flex flex-wrap gap-3">
        <label className="flex min-w-0 flex-col gap-1 text-xs">
          Account
          <select className={selectClass} value={account} onChange={(e) => setAccount(e.target.value)}>
            <option value="">All accounts</option>
            {accounts.data?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </select>
        </label>
        {sorts && (
          <label className="flex flex-col gap-1 text-xs">
            Suggestion order
            <select className={selectClass} value={sort} onChange={(e) => setSort(e.target.value as Sort)}>
              <option value="oldest">Oldest first</option>
              <option value="confidence">Strongest first</option>
              <option value="difference">Largest difference first</option>
            </select>
          </label>
        )}
      </div>
      {accounts.error && <ErrorText>{`Could not load the accounts: ${accounts.error.message}`}</ErrorText>}

      {summary.isPending && (
        <p role="status" className="text-sm">
          Checking attention items…
        </p>
      )}
      {summary.error && (
        <div role="alert" className="rounded-lg border border-destructive p-3 text-sm">
          <p>{`Needs attention could not be checked: ${summary.error.message}`}</p>
          <Button className="mt-2" variant="outline" onClick={() => void summary.refetch()}>
            Retry attention checks
          </Button>
        </div>
      )}
      {clear && (
        <p role="status" className="text-sm">
          {clear}
        </p>
      )}

      {summary.data &&
        shown.map((type, i) => {
          const first = i === 0 || shown[i - 1].level !== type.level;
          const level = levelOf(summary.data, type.level);
          return (
            <div key={type.key} className="space-y-2">
              {!selected && first && isQuiet(type.level) && level && (
                <p className="pt-2 text-sm font-medium text-muted-foreground">{level.title}</p>
              )}
              <Card
                role="region"
                aria-label={type.title}
                className={cn(type.level === "problem" && "border-warning/40", isQuiet(type.level) && "bg-muted/30")}
              >
                <TypeHeading
                  type={type}
                  as="h2"
                  quiet={isQuiet(type.level)}
                  levelTitle={levelOf(summary.data, "problem")?.title}
                >
                  <DismissAll type={type} account={account} />
                </TypeHeading>
                <div className="mt-3">
                  <TypeBody
                    type={type}
                    summary={summary.data}
                    account={account}
                    sort={sort}
                    focus={selected?.key === type.key ? card : null}
                    late={late}
                    entries={entries}
                    review={review}
                    auto={auto}
                  />
                </div>
              </Card>
            </div>
          );
        })}
    </div>
  );
}

function TypeBody({
  type,
  summary,
  account,
  sort,
  focus,
  late,
  entries,
  review,
  auto,
}: {
  type: AttentionType;
  summary: AttentionSummary;
  account: string;
  sort: Sort;
  focus: string | null;
  late: ReturnType<typeof useLateBills>;
  entries: ReturnType<typeof useUnmatchedEntries>;
  review: ReturnType<typeof useReviewSummary>;
  auto: ReturnType<typeof useAutoConfirmed>;
}) {
  const body = bodyOf(type);
  const nothing = (
    <p role="status" className="text-sm text-muted-foreground">
      Nothing here now.
    </p>
  );
  switch (body) {
    case "late_bills":
      return (
        <BodyState query={late} what="late bills">
          {(all) => (
            <LateBillsList
              bills={all.filter((b) => !account || b.account_id === account)}
              focus={focus}
              empty={nothing}
            />
          )}
        </BodyState>
      );
    case "unmatched_entries":
      // Entries recorded after the fact that no bank transaction has
      // matched (#1188), each with Find transaction and Edit entry.
      return (
        <BodyState query={entries} what="unmatched entries">
          {(all) => (
            <LateBillsList
              bills={all.filter((b) => !account || b.account_id === account)}
              focus={focus}
              entries
              empty={nothing}
            />
          )}
        </BodyState>
      );
    case "auto_confirmed":
      return (
        <BodyState query={auto} what="what was confirmed automatically">
          {(rows) => (rows.length ? <AutoConfirmedList rows={rows} focus={focus} /> : nothing)}
        </BodyState>
      );
    case "uncategorized":
    case "reconciliation_adjustments":
      return (
        <div className="space-y-2">
          {body === "uncategorized" && <UncategorizedCounts type={type} days={summary.uncategorized_days} />}
          <BodyState query={review} what="the accounts">
            {(data) => {
              const rows = reviewAccounts(data, body, account);
              return rows.length ? <ReviewAccountLinks rows={rows} type={body} /> : nothing;
            }}
          </BodyState>
        </div>
      );
    case "bank_connections":
      // A bank login is not one account's: the account filter does not apply.
      return <BankConnectionsBody nothing={nothing} />;
    case "rules_to_closed_accounts":
      return <ClosedTargetRulesBody nothing={nothing} />;
    case "split_entries":
      return <SplitEntriesBody account={account} focus={focus} nothing={nothing} />;
    case "uncategorized_other":
      return (
        <BodyState query={review} what="the transactions">
          {(data) =>
            data.uncategorized_other.count > 0 || account ? (
              <UncategorizedOther other={data.uncategorized_other} account={account} />
            ) : (
              nothing
            )
          }
        </BodyState>
      );
    case "stale_prices":
      return <StalePricesBody account={account} focus={focus} nothing={nothing} />;
    case "suggestions":
      return <SuggestionCards type={type} account={account} sort={sort} focus={focus} />;
    default:
      return null;
  }
}

/** Holdings valued at a stale price (#1457), one account at a time. */
function StalePricesBody({
  account,
  focus,
  nothing,
}: {
  account: string;
  focus: string | null;
  nothing: React.ReactNode;
}) {
  const read = useStalePrices(account);
  return (
    <BodyState query={read} what="the holdings">
      {(rows) => (rows.length ? <StalePricesList accounts={rows} focus={focus} /> : nothing)}
    </BodyState>
  );
}

function ClosedTargetRulesBody({ nothing }: { nothing: React.ReactNode }) {
  const rules = useClosedTargetRules();
  return (
    <BodyState query={rules} what="the rules">
      {(rows) => (rows.length ? <ClosedTargetRulesList rules={rows} /> : nothing)}
    </BodyState>
  );
}

function BankConnectionsBody({ nothing }: { nothing: React.ReactNode }) {
  const logins = useBankLogins();
  return (
    <BodyState query={logins} what="the bank connections">
      {(rows) => (rows.length ? <BankConnectionsList logins={rows} /> : nothing)}
    </BodyState>
  );
}

/** Split entries to merge (#1042): one item per destination account with
 * bank rows that could settle its entries. */
function SplitEntriesBody({
  account,
  focus,
  nothing,
}: {
  account: string;
  focus: string | null;
  nothing: React.ReactNode;
}) {
  const read = useSplitEntries(account);
  return (
    <BodyState query={read} what="the split entries">
      {(groups) => {
        const listed = listedForAttention(groups);
        return listed.length ? <SplitEntriesList groups={listed} focus={focus} /> : nothing;
      }}
    </BodyState>
  );
}

/** One chip per type with something in it (and the selected one), in rows
 * by level (#770): All with the problems and decisions first, then the
 * quieter recommendations and what was done, each row led by its level's
 * title so a title never ends up on another line than its chips (above
 * them on a phone). A problem or decision shows what it adds to the counted
 * total, as the Dashboard's tabs do (uncategorized: the recent ones); a
 * quieter chip shows its own count; no chip shows a zero. Real toggle
 * buttons: aria-pressed says which is selected, and the count is part of
 * each name. */
function TypeChips({
  summary,
  selected,
  onSelect,
}: {
  summary: AttentionSummary;
  selected: string | null;
  onSelect: (key: string | null) => void;
}) {
  const visible = summary.types.filter((t) => t.count > 0 || t.key === selected);
  const problems = levelOf(summary, "problem")?.title;
  const chip = (key: string | null, label: React.ReactNode, count: number | null, quiet = false) => (
    <button
      key={key ?? "all"}
      type="button"
      aria-pressed={selected === key}
      onClick={() => onSelect(key)}
      className={cn(
        "inline-flex min-h-8 max-w-full items-center gap-2 rounded-full border px-3 py-1 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        selected === key
          ? "border-foreground bg-foreground text-background"
          : quiet
            ? "border-dashed border-border text-muted-foreground hover:bg-muted"
            : "border-border bg-card hover:bg-muted",
      )}
    >
      {label}
      {count !== null && (
        <>
          {" "}
          <span className="text-xs">{count}</span>
        </>
      )}
    </button>
  );
  const typeChip = (t: AttentionType) => {
    const quiet = isQuiet(t.level);
    // No number at zero (a selected type that has emptied), at every level.
    const n = quiet ? t.count : t.counted;
    const count = n > 0 ? n : null;
    return chip(
      t.key,
      <span className="inline-flex min-w-0 items-center gap-2">
        {t.level === "problem" && <ProblemMarker label={problems} />}
        <span className="min-w-0 break-words">{t.title}</span>
      </span>,
      count,
      quiet,
    );
  };
  const quietRows = (["recommended", "done"] as const)
    .map((key) => ({ level: levelOf(summary, key), types: visible.filter((t) => t.level === key) }))
    .filter((row) => row.level && row.types.length > 0);
  return (
    <div role="group" aria-label="Filter by type" className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        {chip(null, "All", summary.counted)}
        {visible.filter((t) => !isQuiet(t.level)).map(typeChip)}
      </div>
      {quietRows.map(({ level, types }) => (
        <div key={level!.key} className="flex flex-col gap-2 pt-1 sm:flex-row sm:items-center sm:gap-3 sm:pt-0">
          <span id={`attention-chips-${level!.key}`} className="text-sm text-muted-foreground sm:w-36 sm:shrink-0">
            {level!.title}
          </span>
          <div
            role="group"
            aria-labelledby={`attention-chips-${level!.key}`}
            className="flex min-w-0 flex-wrap items-center gap-2"
          >
            {types.map(typeChip)}
          </div>
        </div>
      ))}
    </div>
  );
}
