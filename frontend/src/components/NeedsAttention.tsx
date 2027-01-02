/* The Dashboard's Needs attention card (#750, #770; decision 154): a calm
 * preview of the Needs attention page. Its header carries the two counted
 * numbers. One type at a time behind tabs: one tab per problem or decide
 * type with something in it, in the summary's order, then one tab for every
 * recommendation; with only one tab, no strip. A panel shows the type's help
 * line and its first items as small cards with the same buttons and links
 * as the page, and a "See all …" link only when it left items out. What was
 * done for the person is one quiet line at the bottom. Words and counts are
 * the summary's (lib/attention.ts); the main navigation links the page. */

import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  attentionPath,
  clearLine,
  levelCount,
  levelOf,
  useAttentionSummary,
  type AttentionLevel,
  type AttentionSummary,
  type AttentionType,
} from "../lib/attention";
import { cn } from "../lib/utils";
import { Badge, Button, Card, CardTitle } from "./ui";
import {
  BankConnectionCards,
  BodyState,
  bodyOf,
  buttonLink,
  CompactCard,
  CompactGrid,
  LateBillCards,
  ProblemMarker,
  ReviewAccountCards,
  reviewAccounts,
  SeeAllLink,
  SplitEntriesCards,
  SuggestionCards,
  UncategorizedCounts,
  useBankLogins,
  useClosedTargetRules,
  ClosedTargetRulesList,
  useLateBills,
  useReviewSummary,
  useUnmatchedEntries,
} from "./AttentionTypes";
import { listedForAttention, useSplitEntries } from "./register/Merge";
import { LateTransfers } from "./LateTransfers";

/** How many items a panel shows. */
const PREVIEW = 3;

/** The key of the one tab that holds every recommendation (no type has it). */
const RECOMMENDATIONS = "level:recommended";

/** A tab: a problem or decide type, or the recommendations together.
 * `count` is what the tab adds to the counted total (the recommendations'
 * own count for their tab); null when a listed type adds nothing. */
type Tab = {
  key: string;
  title: string;
  count: number | null;
  problem: boolean;
  type?: AttentionType;
  level?: AttentionLevel;
};

/** The tabs: each problem or decide type with something in it, then the
 * recommendations together; `keep` (the selected tab) stays even when its
 * count has dropped to zero, without a number. */
function tabsOf(summary: AttentionSummary, keep: string | null): Tab[] {
  const tabs: Tab[] = summary.types
    .filter((t) => (t.level === "problem" || t.level === "decide") && (t.count > 0 || t.key === keep))
    .map((t) => ({
      key: t.key,
      title: t.title,
      // Uncategorized transactions count only inside the window.
      count: t.counted > 0 ? t.counted : null,
      problem: t.level === "problem",
      type: t,
    }));
  const recommended = levelOf(summary, "recommended");
  if (recommended && (recommended.count > 0 || keep === RECOMMENDATIONS))
    tabs.push({
      key: RECOMMENDATIONS,
      title: recommended.title,
      count: recommended.count > 0 ? recommended.count : null,
      problem: false,
      level: recommended,
    });
  return tabs;
}

/** Whether a tab has nothing in it now (only the selected tab can). */
const emptied = (tab: Tab) => (tab.type ? tab.type.count : (tab.level?.count ?? 0)) === 0;

const slug = (key: string) => key.replace(/[^a-zA-Z0-9_-]/g, "-");
const tabId = (key: string) => `attention-tab-${slug(key)}`;
const panelId = (key: string) => `attention-panel-${slug(key)}`;

export default function NeedsAttention() {
  const summary = useAttentionSummary();
  // Both read the unmatched report: mounted together, they share one fetch.
  const late = useLateBills();
  const entries = useUnmatchedEntries();
  const review = useReviewSummary();
  const data = summary.data;
  const counts = data ? [levelOf(data, "problem"), levelOf(data, "decide")] : [];
  const done = data?.types.filter((t) => t.level === "done" && t.count > 0) ?? [];

  // The selection (#770): the first tab (the most urgent) when the counts
  // first arrive, pinned there; after that only the person moves it. A
  // refresh that adds a more urgent type does not, and the selected tab
  // stays while the person is on it even when its type empties (so a card
  // just decided keeps its Undo); it goes when they pick another tab, or on
  // the next visit. Nothing is remembered between visits.
  const [picked, setPicked] = useState<string | null>(null);
  const tabs = data ? tabsOf(data, picked) : [];
  const current = tabs.find((t) => t.key === picked) ?? tabs[0];
  const firstKey = tabs[0]?.key ?? null;
  const pickedMissing = picked === null || !tabs.some((t) => t.key === picked);
  useEffect(() => {
    if (data && pickedMissing && firstKey !== picked) setPicked(firstKey);
  }, [data, pickedMissing, firstKey, picked]);

  // A panel stays mounted once shown (hidden while another tab is
  // selected), so a decided card keeps its outcome and Undo across a round
  // trip; a tab never shown is never mounted, so it reads nothing.
  const [visited, setVisited] = useState<ReadonlySet<string>>(() => new Set());
  const currentKey = current?.key;
  useEffect(() => {
    if (currentKey && !visited.has(currentKey)) setVisited((was) => new Set([...was, currentKey]));
  }, [currentKey, visited]);
  const mounted = tabs.filter((t) => t.key === currentKey || visited.has(t.key));

  // Under a selected tab whose type has just emptied, the all-clear line
  // waits until the person leaves it.
  const clear = data && !(current && emptied(current)) ? clearLine(data) : null;
  const strip = tabs.length > 1;
  const problems = data ? levelOf(data, "problem")?.title : undefined;

  return (
    <Card className="min-w-0" role="region" aria-label="Needs attention">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <CardTitle className="mb-0">Needs attention</CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          {counts.map(
            (level) =>
              level &&
              level.counted > 0 && (
                <Badge key={level.key} variant={level.key === "problem" ? "amber" : "default"}>
                  {levelCount(level)}
                </Badge>
              ),
          )}
        </div>
      </div>
      {summary.isPending && (
        <p role="status" className="mt-4 text-sm">
          Checking attention items…
        </p>
      )}
      {summary.error && (
        <div role="alert" className="mt-4 rounded-lg border border-destructive p-3 text-sm">
          <p>{`Needs attention could not be checked: ${summary.error.message}`}</p>
          <Button className="mt-2" variant="outline" onClick={() => void summary.refetch()}>
            Retry attention checks
          </Button>
        </div>
      )}
      {clear && (
        <p role="status" className="mt-4 text-sm">
          {clear}
        </p>
      )}
      {data && current && (
        <div className="mt-4">
          {strip ? (
            <TabStrip tabs={tabs} current={current.key} mounted={mounted} onPick={setPicked} problems={problems} />
          ) : (
            <h3 id={tabId(current.key)} className="flex flex-wrap items-center gap-2 text-base font-semibold">
              <TabLabel tab={current} problems={problems} />
            </h3>
          )}
          {/* One parent and stable keys in both layouts, so a panel is not
              remounted when a second tab appears or the strip goes. */}
          <div className={strip ? "mt-4" : "mt-3"}>
            {mounted.map((tab) => (
              <div
                key={tab.key}
                role={strip ? "tabpanel" : "region"}
                id={panelId(tab.key)}
                aria-labelledby={tabId(tab.key)}
                hidden={tab.key !== current.key}
                tabIndex={strip ? 0 : undefined}
                className="rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-4 focus-visible:ring-offset-card"
              >
                <Panel tab={tab} summary={data} late={late} entries={entries} review={review} />
              </div>
            ))}
          </div>
        </div>
      )}
      {data && done.length > 0 && (
        <div className="mt-5 space-y-1 border-t border-border pt-3">
          {done.map((t) => (
            <DoneLine key={t.key} type={t} level={levelOf(data, "done")} />
          ))}
        </div>
      )}
    </Card>
  );
}

/** A tab's words: the warning marker (spoken as the problems' level title)
 * for a problem, the title, and its number when it has one. */
function TabLabel({ tab, problems }: { tab: Tab; problems?: string }) {
  return (
    <>
      {tab.problem && <ProblemMarker label={problems} />}
      <span>{tab.title}</span>
      {/* A space, so the count reads as its own word in the tab's name. */}
      {tab.count !== null && " "}
      {tab.count !== null && (
        <Badge variant={tab.problem ? "amber" : "default"}>
          {tab.count}
        </Badge>
      )}
    </>
  );
}

/** The tabs (the ARIA tabs pattern): one tab stop, the arrow keys move
 * between tabs and select as they go, Home and End jump to either end. On a
 * phone the strip scrolls sideways inside itself (one row; a cut-off tab
 * shows there is more, and focus scrolls a tab into view); from `sm` up it
 * wraps. The divider is the strip's own bottom edge, below every row, and
 * each tab's underline sits directly under its label, so a wrapped strip
 * reads the same as one row. Every tab has the same weight: the selected one
 * is marked by its colour, its underline and aria-selected, so selecting a
 * tab changes no width and nothing moves. */
function TabStrip({
  tabs,
  current,
  mounted,
  onPick,
  problems,
}: {
  tabs: Tab[];
  current: string;
  /** The tabs whose panels are in the document (aria-controls names only those). */
  mounted: Tab[];
  onPick: (key: string) => void;
  problems?: string;
}) {
  const refs = useRef(new Map<string, HTMLButtonElement>());
  const move = (to: number) => {
    const tab = tabs[(to + tabs.length) % tabs.length];
    onPick(tab.key);
    refs.current.get(tab.key)?.focus();
  };
  const onKeyDown = (e: React.KeyboardEvent, i: number) => {
    const to =
      e.key === "ArrowRight"
        ? i + 1
        : e.key === "ArrowLeft"
          ? i - 1
          : e.key === "Home"
            ? 0
            : e.key === "End"
              ? tabs.length - 1
              : null;
    if (to === null) return;
    e.preventDefault();
    move(to);
  };
  return (
    <div
      role="tablist"
      aria-label="Needs attention by type"
      className="flex gap-x-5 gap-y-1 overflow-x-auto border-b border-border pb-1 [scrollbar-width:thin] sm:flex-wrap sm:overflow-visible"
    >
      {tabs.map((tab, i) => {
        const selected = tab.key === current;
        return (
          <button
            key={tab.key}
            ref={(el) => {
              if (el) refs.current.set(tab.key, el);
              else refs.current.delete(tab.key);
            }}
            type="button"
            role="tab"
            id={tabId(tab.key)}
            aria-selected={selected}
            aria-controls={mounted.some((m) => m.key === tab.key) ? panelId(tab.key) : undefined}
            tabIndex={selected ? 0 : -1}
            onClick={() => onPick(tab.key)}
            onKeyDown={(e) => onKeyDown(e, i)}
            className={cn(
              "inline-flex min-h-10 shrink-0 items-center gap-2 whitespace-nowrap rounded-sm border-b-2 px-1 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
              selected
                ? "border-primary text-foreground"
                : "border-transparent text-muted-foreground hover:border-border hover:text-foreground",
            )}
          >
            <TabLabel tab={tab} problems={problems} />
          </button>
        );
      })}
    </div>
  );
}

/** A tab's panel: a problem or decide type's first items, or the
 * recommendations. */
function Panel({
  tab,
  summary,
  late,
  entries,
  review,
}: {
  tab: Tab;
  summary: AttentionSummary;
  late: ReturnType<typeof useLateBills>;
  entries: ReturnType<typeof useUnmatchedEntries>;
  review: ReturnType<typeof useReviewSummary>;
}) {
  if (tab.type)
    return <TypePanel type={tab.type} summary={summary} late={late} entries={entries} review={review} />;
  return <RecommendationsPanel level={tab.level} summary={summary} />;
}

/** A problem or decide type: its help line and its first items (or its own
 * read's loading or error state), then "See all …" when items were left out. */
function TypePanel({
  type,
  summary,
  late,
  entries,
  review,
}: {
  type: AttentionType;
  summary: AttentionSummary;
  late: ReturnType<typeof useLateBills>;
  entries: ReturnType<typeof useUnmatchedEntries>;
  review: ReturnType<typeof useReviewSummary>;
}) {
  const body = bodyOf(type);
  // "See all 5 late bills", "See all 7 payment variations": the type's own
  // title, in the sentence.
  const allOf = `See all ${type.count} ${type.title.toLowerCase()}`;
  let items: React.ReactNode = null;
  if (body === "late_bills") {
    items = (
      <BodyState query={late} what="late bills">
        {(bills) => {
          const shown = bills.slice(0, PREVIEW);
          return (
            <>
              <LateBillCards bills={shown} empty={<Nothing />} />
              {type.count > shown.length && <SeeAllLink type={type} text={allOf} />}
            </>
          );
        }}
      </BodyState>
    );
  } else if (body === "unmatched_entries") {
    // The same buttons as the page (#1188).
    items = (
      <BodyState query={entries} what="unmatched entries">
        {(rows) => {
          const shown = rows.slice(0, PREVIEW);
          return (
            <>
              <LateBillCards bills={shown} entries empty={<Nothing />} />
              {type.count > shown.length && <SeeAllLink type={type} text={allOf} />}
            </>
          );
        }}
      </BodyState>
    );
  } else if (body === "late_transfers") {
    items = <><LateTransfers limit={PREVIEW} preview />
      {type.count > PREVIEW && <SeeAllLink type={type} text={allOf} />}
    </>;
  } else if (body === "bank_connections") {
    items = <BankConnectionsPreview type={type} />;
  } else if (body === "rules_to_closed_accounts") {
    items = <ClosedTargetRulesPreview type={type} />;
  } else if (body === "split_entries") {
    items = <SplitEntriesPreview type={type} />;
  } else if (body === "suggestions") {
    items = (
      <>
        <SuggestionCards type={type} account="" sort="oldest" focus={null} limit={PREVIEW} />
        {type.count > PREVIEW && <SeeAllLink type={type} text={allOf} />}
      </>
    );
  } else if (body === "uncategorized" || body === "reconciliation_adjustments") {
    items = (
      <>
        {body === "uncategorized" && <UncategorizedCounts type={type} days={summary.uncategorized_days} />}
        <BodyState query={review} what="the accounts">
          {(data) => {
            // The accounts with the most rows first.
            const rows = reviewAccounts(data, body, "").sort(
              (a, b) => b.count - a.count || a.account.name.localeCompare(b.account.name),
            );
            return (
              <>
                {rows.length ? <ReviewAccountCards rows={rows.slice(0, PREVIEW)} type={body} /> : <Nothing />}
                {rows.length > PREVIEW && <SeeAllLink type={type} text={`See all ${rows.length} accounts`} />}
              </>
            );
          }}
        </BodyState>
      </>
    );
  } else {
    // A kind this version cannot draw: nothing is shown, so the page is.
    const what = type.title.toLowerCase();
    items =
      type.count > 0 ? (
        <SeeAllLink type={type} text={type.count === 1 ? `See 1 ${what}` : `See all ${type.count} ${what}`} />
      ) : (
        <Nothing />
      );
  }
  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">{type.help}</p>
      {items}
    </div>
  );
}

/** The bank logins that need the person, the first few as small cards. */
function BankConnectionsPreview({ type }: { type: AttentionType }) {
  const logins = useBankLogins();
  return (
    <BodyState query={logins} what="the bank connections">
      {(rows) => (
        <>
          {rows.length ? <BankConnectionCards logins={rows.slice(0, PREVIEW)} /> : <Nothing />}
          {rows.length > PREVIEW && <SeeAllLink type={type} text={`See all ${rows.length} bank logins`} />}
        </>
      )}
    </BodyState>
  );
}

/** Rules to closed accounts (#1105): the first few warnings. */
function ClosedTargetRulesPreview({ type }: { type: AttentionType }) {
  const rules = useClosedTargetRules();
  return (
    <BodyState query={rules} what="the rules">
      {(rows) => (
        <>
          {rows.length ? <ClosedTargetRulesList rules={rows.slice(0, PREVIEW)} /> : <Nothing />}
          {rows.length > PREVIEW && <SeeAllLink type={type} text={`See all ${rows.length} rules`} />}
        </>
      )}
    </BodyState>
  );
}

/** Split entries to merge (#1042): the first few accounts as small cards. */
function SplitEntriesPreview({ type }: { type: AttentionType }) {
  const read = useSplitEntries();
  return (
    <BodyState query={read} what="the split entries">
      {(groups) => {
        const listed = listedForAttention(groups);
        return (
          <>
            {listed.length ? <SplitEntriesCards groups={listed.slice(0, PREVIEW)} /> : <Nothing />}
            {listed.length > PREVIEW && <SeeAllLink type={type} text={`See all ${listed.length} accounts`} />}
          </>
        );
      }}
    </BodyState>
  );
}

/** A selected tab whose type has emptied, kept while the person is on it. */
function Nothing() {
  return (
    <p role="status" className="text-sm text-muted-foreground">
      Nothing here now.
    </p>
  );
}

/** Every recommendation together: the level's help line, then one card per
 * recommended type with something in it, each with "Review N", which opens
 * the page filtered to that type. */
function RecommendationsPanel({ level, summary }: { level?: AttentionLevel; summary: AttentionSummary }) {
  const types = summary.types.filter((t) => t.level === "recommended" && t.count > 0);
  return (
    <div className="space-y-3">
      {level?.help && <p className="text-sm text-muted-foreground">{level.help}</p>}
      {types.length === 0 ? (
        <Nothing />
      ) : (
        <CompactGrid>
          {types.map((t) => (
            <CompactCard
              key={t.key}
              name={t.title}
              fact={t.help}
              action={
                <Link to={attentionPath(t.key)} className={buttonLink} aria-label={`Review ${t.count}: ${t.title}`}>
                  Review {t.count}
                </Link>
              }
            />
          ))}
        </CompactGrid>
      )}
    </div>
  );
}

/** What was done for the person, as one quiet line: "Done for you ·
 * 2 confirmed automatically", and a link to that type on the page. */
function DoneLine({ type, level }: { type: AttentionType; level?: AttentionLevel }) {
  const text = type.count === 1 ? "See it" : "See them";
  return (
    <p className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-sm text-muted-foreground">
      <span>
        {level && `${level.title} · `}
        {type.count} {type.title.toLowerCase()}
      </span>
      <Link
        to={attentionPath(type.key)}
        className="text-primary underline"
        aria-label={`${text}: ${type.title}, on the Needs attention page`}
      >
        {text}
      </Link>
    </p>
  );
}
