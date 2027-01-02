import { useState } from "react";
import { Link } from "react-router-dom";
import { ChevronDown, ChevronRight } from "lucide-react";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { TagDot } from "../../components/TagLabels";
import { Card } from "../../components/ui";
import { formatMoney, moneySign } from "../../lib/money";
import type { TagBrief, TagColor } from "../../lib/tags";
import { cn } from "../../lib/utils";
import type { DayRange } from "./periods";
import {
  EXPENSES,
  changeWords,
  sharePercent,
  useFilteredSpendingSummary,
  useSpendingChart,
  useSpendingTransactionsLink,
  type SpendingChart,
  type SpendingGroup,
  type SpendingSummary,
} from "./summary";

export type WhereView = "categories" | "payees" | "tags";

type SpendingChartBar = SpendingChart["bars"][number];

const VIEW_OPTIONS = [
  { value: "categories", label: "Categories" },
  { value: "payees", label: "Payees" },
  { value: "tags", label: "Tags" },
] as const;

/** How many top-level categories or tags a list asks for (the route's cap) and
 * how many payees. A list that is cut short says how many more there are. */
const CATEGORY_LIMIT = 200;
export const PAYEE_LIMIT = 50;

/** The payee group for rows with no payee (GET /spending/summary). */
const NO_PAYEE = "(none)";

function ViewTransactions({ to, what }: { to: string; what: string }) {
  return (
    // The name starts with the visible words, so a voice user can say them.
    <Link
      to={to}
      aria-label={`View transactions for ${what}`}
      className="shrink-0 text-sm font-medium text-primary hover:underline"
    >
      View transactions
    </Link>
  );
}

/** The link's width where a row has none, so the amounts stay in line. */
function NoTransactionsLink() {
  return (
    <span aria-hidden="true" className="invisible shrink-0 text-sm font-medium">
      View transactions
    </span>
  );
}

/** One row: name (or its open/close button), its share and one more fact (the
 * change, or how many transactions) above a bar, then the amount and the link. */
function GroupRow({
  name,
  dot,
  rest = false,
  toggle,
  total,
  share,
  detail,
  link,
}: {
  name: string;
  /** A tag's color. */
  dot?: TagColor;
  /** What is in no group: drawn quieter than the groups. */
  rest?: boolean;
  toggle?: { open: boolean; onToggle: () => void };
  total: string;
  share: { label: string; width: number } | null;
  detail: string | null;
  link: string | null;
}) {
  const facts = [share?.label, detail].filter(Boolean).join(" · ");
  return (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-2 py-3.5">
      <div className="min-w-0 flex-[1_1_20rem] space-y-2">
        <div className="flex items-baseline justify-between gap-3">
          {toggle ? (
            <button
              type="button"
              aria-expanded={toggle.open}
              onClick={toggle.onToggle}
              className="inline-flex items-center gap-1.5 rounded-sm text-left font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {toggle.open ? (
                <ChevronDown aria-hidden="true" className="size-3.5 text-muted-foreground" />
              ) : (
                <ChevronRight aria-hidden="true" className="size-3.5 text-muted-foreground" />
              )}
              {dot && <TagDot color={dot} />}
              {name}
            </button>
          ) : (
            <span className={cn("min-w-0 truncate", rest ? "text-muted-foreground" : "font-semibold")}>
              {dot && <TagDot color={dot} className="mr-1.5 inline-block" />}
              {name}
            </span>
          )}
          {facts && <span className="shrink-0 text-xs text-muted-foreground sm:text-sm">{facts}</span>}
        </div>
        <div aria-hidden="true" className="h-2 overflow-hidden rounded-full bg-muted">
          <div className={cn("h-full rounded-full", rest ? "bg-(--tag-grey)" : "bg-primary")} style={{ width: `${share?.width ?? 0}%` }} />
        </div>
      </div>
      <span className="w-28 shrink-0 text-right text-base font-semibold">{formatMoney(total)}</span>
      {link ? <ViewTransactions to={link} what={name} /> : <NoTransactionsLink />}
    </div>
  );
}

/** A category's sub-categories, opened in place: the same call with the
 * category's path (#819). Rows with sub-categories of their own open too. In
 * the Tags view a tag opens to its top-level categories (`key` null), and
 * every figure and link under it is that tag's. */
type Parent = { key: string | null; name: string };

function SubCategories({ parent, tag, range }: { parent: Parent; tag?: TagBrief; range: DayRange }) {
  const query = useFilteredSpendingSummary({
    group_by: "category",
    rollup: true,
    ...(parent.key ? { category: parent.key } : {}),
    ...(tag ? { tag: tag.id } : {}),
    start: range.start,
    end: range.end,
    limit: CATEGORY_LIMIT,
  });
  const what = `${parent.name} ${parent.key ? "sub-categories" : "categories"}`;
  return (
    <div className="pb-2.5 pl-5">
      <QueryState
        query={query}
        what={what}
        isEmpty={(d) => d.groups.length === 0}
        empty={<p className="py-2 text-sm text-muted-foreground">Nothing in {parent.name} in this period.</p>}
      >
        {(data) => (
          <ul aria-label={what}>
            {data.groups.map((g) => (
              <SubCategoryRow key={g.key} group={g} parent={parent} tag={tag} range={range} />
            ))}
          </ul>
        )}
      </QueryState>
    </div>
  );
}

function SubCategoryRow({
  group,
  parent,
  tag,
  range,
}: {
  group: SpendingGroup;
  parent: Parent;
  tag?: TagBrief;
  range: DayRange;
}) {
  const [open, setOpen] = useState(false);
  const transactionsLink = useSpendingTransactionsLink();
  // Rows posted to the parent itself come back under the parent's own path;
  // a Transactions link to that path would list the whole subtree, so the
  // row has none.
  const own = group.key === parent.key;
  const name = own ? `${parent.name} (not in a sub-category)` : group.name;
  return (
    <li>
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 py-2">
        <span className="min-w-0 flex-[1_1_20rem] text-muted-foreground">
          {group.has_children ? (
            <button
              type="button"
              aria-expanded={open}
              onClick={() => setOpen(!open)}
              className="inline-flex items-center gap-1.5 rounded-sm text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {open ? (
                <ChevronDown aria-hidden="true" className="size-3.5" />
              ) : (
                <ChevronRight aria-hidden="true" className="size-3.5" />
              )}
              {name}
            </button>
          ) : (
            name
          )}
        </span>
        <span className="w-28 shrink-0 text-right font-medium">{formatMoney(group.total)}</span>
        {own ? (
          <NoTransactionsLink />
        ) : (
          <ViewTransactions
            to={transactionsLink({
              category: group.key,
              start: range.start,
              end: range.end,
              ...(tag ? { tag: tag.id } : {}),
            })}
            what={tag ? `${tag.name}, ${name}` : name}
          />
        )}
      </div>
      {open && <SubCategories parent={group} tag={tag} range={range} />}
    </li>
  );
}

function CategoryRow({
  bar,
  previousName,
  range,
}: {
  bar: SpendingChartBar;
  previousName: string;
  range: DayRange;
}) {
  const [open, setOpen] = useState(false);
  const transactionsLink = useSpendingTransactionsLink();
  return (
    <li className="border-t border-border">
      <GroupRow
        name={bar.name}
        toggle={bar.has_children ? { open, onToggle: () => setOpen(!open) } : undefined}
        total={bar.total}
        share={sharePercent(bar.share_pct, bar.total)}
        detail={bar.change == null ? null : changeWords(bar.change, previousName)}
        link={transactionsLink({ category: bar.key, start: range.start, end: range.end })}
      />
      {open && <SubCategories parent={{ key: bar.key, name: bar.name }} range={range} />}
    </li>
  );
}

function TotalRow({ total, range }: { total: string; range: DayRange }) {
  const transactionsLink = useSpendingTransactionsLink();
  return (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-2 border-t border-border pt-3.5">
      <span className="min-w-0 flex-[1_1_20rem] font-semibold">Total</span>
      <span className="w-28 shrink-0 text-right text-base font-semibold">{formatMoney(total)}</span>
      <ViewTransactions
        to={transactionsLink({ category: EXPENSES, start: range.start, end: range.end })}
        what="all spending"
      />
    </div>
  );
}

const noGroups = (d: SpendingSummary) => d.groups.length === 0;

/** By category: the spending chart read (#1333), the same answer the tiles
 * above read; each bar's share and change are the server's. */
function Categories({ range, previous, previousName }: { range: DayRange; previous: DayRange; previousName: string }) {
  const chart = useSpendingChart(range, previous);
  return (
    <QueryState
      query={chart}
      what="spending by category"
      isEmpty={(d) => d.bars.length === 0}
      empty={<p className="border-t border-border pt-4 text-sm text-muted-foreground">No spending in this period.</p>}
    >
      {(data) => (
        <>
          <ul aria-label="Spending by category">
            {data.bars.map((bar) => (
              <CategoryRow key={bar.key} bar={bar} previousName={previousName} range={range} />
            ))}
          </ul>
          <TotalRow total={data.total} range={range} />
        </>
      )}
    </QueryState>
  );
}

/** By payee: the summary read; each payee's share and change are the
 * server's, as a category's are. */
function Payees({ range, previous, previousName }: { range: DayRange; previous: DayRange; previousName: string }) {
  const transactionsLink = useSpendingTransactionsLink();
  const summary = useFilteredSpendingSummary({
    group_by: "payee",
    start: range.start,
    end: range.end,
    limit: PAYEE_LIMIT,
    previous_start: previous.start,
    previous_end: previous.end,
  });
  return (
    <QueryState
      query={summary}
      what="spending by payee"
      isEmpty={noGroups}
      empty={<p className="border-t border-border pt-4 text-sm text-muted-foreground">No spending in this period.</p>}
    >
      {(data) => (
        <>
          <ul aria-label="Spending by payee">
            {data.groups.map((g) => {
              const none = g.key === NO_PAYEE;
              const name = none ? "No payee" : g.name;
              return (
                <li key={g.key} className="border-t border-border">
                  <GroupRow
                    name={name}
                    total={g.total}
                    share={sharePercent(g.share_pct, g.total)}
                    detail={g.change == null ? null : changeWords(g.change, previousName)}
                    link={none ? null : transactionsLink({ payee: g.key, start: range.start, end: range.end })}
                  />
                </li>
              );
            })}
          </ul>
          <MoreGroups summary={data} noun="payees" />
          <TotalRow total={data.grand_total} range={range} />
        </>
      )}
    </QueryState>
  );
}

/** How many groups a list that was cut short leaves out. */
function MoreGroups({ summary, noun }: { summary: SpendingSummary; noun: string }) {
  const more = summary.group_count - summary.groups.length;
  if (!summary.truncated || more <= 0) return null;
  return (
    <p className="border-t border-border py-3 text-sm text-muted-foreground">
      The {summary.groups.length} largest {noun} are shown; {more} more {more === 1 ? "is" : "are"} in the total.
    </p>
  );
}

const transactionsCounted = (n: number) => `${n} ${n === 1 ? "transaction" : "transactions"}`;

/** One tag, opening to its categories. In another tag's report it is what the
 * two share, which no list of transactions or categories can be limited to. */
function TagRow({ group, tag, shared, range }: { group: SpendingGroup; tag: TagBrief; shared: boolean; range: DayRange }) {
  const [open, setOpen] = useState(false);
  const transactionsLink = useSpendingTransactionsLink();
  return (
    <li className="border-t border-border">
      <GroupRow
        name={tag.name}
        dot={tag.color}
        toggle={shared ? undefined : { open, onToggle: () => setOpen(!open) }}
        total={group.total}
        share={sharePercent(group.share_pct, group.total)}
        detail={transactionsCounted(group.transaction_count)}
        link={shared ? null : transactionsLink({ tag: tag.id, category: EXPENSES, start: range.start, end: range.end })}
      />
      {open && <SubCategories parent={{ key: null, name: tag.name }} tag={tag} range={range} />}
    </li>
  );
}

/** By tag (#1728): a tag each, then what has none. An amount with two tags
 * counts under both, so the rows can add up to more than the total: the
 * server says how many transactions do and what that adds. */
function Tags({ range }: { range: DayRange }) {
  const transactionsLink = useSpendingTransactionsLink();
  const summary = useFilteredSpendingSummary({
    group_by: "tag",
    start: range.start,
    end: range.end,
    limit: CATEGORY_LIMIT,
  });
  const untagged = (d: SpendingSummary) => (d.no_tag && moneySign(d.no_tag.total) !== 0 ? d.no_tag : null);
  return (
    <QueryState
      query={summary}
      what="spending by tag"
      isEmpty={(d) => noGroups(d) && !untagged(d)}
      empty={<p className="border-t border-border pt-4 text-sm text-muted-foreground">No spending in this period.</p>}
    >
      {(data) => {
        const rest = untagged(data);
        return (
          <>
            <ul aria-label="Spending by tag">
              {data.groups.map(
                (g) =>
                  g.tag && (
                    <TagRow
                      key={g.key}
                      group={g}
                      tag={g.tag}
                      shared={data.tag != null && data.tag.id !== g.key}
                      range={range}
                    />
                  ),
              )}
              {rest && (
                <li className="border-t border-border">
                  <GroupRow
                    name="No tag"
                    rest
                    total={rest.total}
                    share={sharePercent(rest.share_pct, rest.total)}
                    detail={null}
                    link={transactionsLink({
                      untagged: "true",
                      category: EXPENSES,
                      start: range.start,
                      end: range.end,
                    })}
                  />
                </li>
              )}
            </ul>
            <MoreGroups summary={data} noun="tags" />
            <TotalRow total={data.grand_total} range={range} />
            {data.overlap && (
              <p className="pt-3 text-sm text-muted-foreground">
                {transactionsCounted(data.overlap.transaction_count)}{" "}
                {data.overlap.transaction_count === 1 ? "has" : "have"} two{data.overlap.most_tags > 2 && " or more"}{" "}
                tags, so the rows add up to {formatMoney(data.overlap.total)} more than the total.
              </p>
            )}
          </>
        );
      }}
    </QueryState>
  );
}

/** Where it went (#828): the period's spending by top-level category (each
 * opening in place), by payee or by tag, largest first. */
export function WhereItWent({
  view,
  onView,
  range,
  previous,
  previousName,
}: {
  view: WhereView;
  onView: (view: WhereView) => void;
  range: DayRange;
  previous: DayRange;
  previousName: string;
}) {
  return (
    <Card className="space-y-1.5">
      <section aria-labelledby="where-it-went">
        <div className="flex flex-wrap items-center justify-between gap-3 pb-2">
          <h2 id="where-it-went" className="text-base font-semibold">
            Where it went
          </h2>
          <Segmented label="Group by" options={VIEW_OPTIONS} value={view} onChange={onView} />
        </div>
        {view === "tags" ? (
          <Tags range={range} />
        ) : view === "payees" ? (
          <Payees range={range} previous={previous} previousName={previousName} />
        ) : (
          <Categories range={range} previous={previous} previousName={previousName} />
        )}
      </section>
    </Card>
  );
}
