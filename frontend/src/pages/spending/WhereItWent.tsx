import { useState } from "react";
import { Link } from "react-router-dom";
import { ChevronDown, ChevronRight } from "lucide-react";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { Card } from "../../components/ui";
import { formatMoney } from "../../lib/money";
import type { DayRange } from "./periods";
import {
  EXPENSES,
  changeText,
  shareOf,
  useFilteredSpendingSummary,
  useSpendingTransactionsLink,
  type SpendingGroup,
  type SpendingSummary,
} from "./summary";

export type WhereView = "categories" | "payees";

const VIEW_OPTIONS = [
  { value: "categories", label: "Categories" },
  { value: "payees", label: "Payees" },
] as const;

/** How many top-level categories the list asks for (far more than a ledger
 * has) and how many payees (the list says how many more there are). */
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

/** One row: name (or its open/close button), share and change above a bar,
 * then the amount and the link. */
function GroupRow({
  name,
  toggle,
  total,
  grandTotal,
  change,
  link,
}: {
  name: string;
  toggle?: { open: boolean; onToggle: () => void };
  total: string;
  grandTotal: string;
  change: string | null;
  link: string | null;
}) {
  const share = shareOf(total, grandTotal);
  const facts = [share?.label, change].filter(Boolean).join(" · ");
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
              {name}
            </button>
          ) : (
            <span className="min-w-0 truncate font-semibold">{name}</span>
          )}
          {facts && <span className="shrink-0 text-xs text-muted-foreground sm:text-sm">{facts}</span>}
        </div>
        <div aria-hidden="true" className="h-2 overflow-hidden rounded-full bg-muted">
          <div className="h-full rounded-full bg-primary" style={{ width: `${share?.width ?? 0}%` }} />
        </div>
      </div>
      <span className="w-28 shrink-0 text-right text-base font-semibold">{formatMoney(total)}</span>
      {link ? <ViewTransactions to={link} what={name} /> : <span className="w-[8.5rem] shrink-0" />}
    </div>
  );
}

/** The previous period's total for a group: its row there, zero when the
 * previous list was complete and the group was not in it, unknown (null)
 * when that list was cut short. */
function previousTotal(previous: SpendingSummary | undefined, key: string): string | null {
  if (!previous) return null;
  const hit = previous.groups.find((g) => g.key === key);
  if (hit) return hit.total;
  return previous.truncated ? null : "0";
}

/** A category's sub-categories, opened in place: the same call with the
 * category's path (#819). Rows with sub-categories of their own open too. */
function SubCategories({ parent, range }: { parent: SpendingGroup; range: DayRange }) {
  const query = useFilteredSpendingSummary({
    group_by: "category",
    rollup: true,
    category: parent.key,
    start: range.start,
    end: range.end,
    limit: CATEGORY_LIMIT,
  });
  return (
    <div className="pb-2.5 pl-5">
      <QueryState
        query={query}
        what={`${parent.name} sub-categories`}
        isEmpty={(d) => d.groups.length === 0}
        empty={<p className="py-2 text-sm text-muted-foreground">Nothing in {parent.name} in this period.</p>}
      >
        {(data) => (
          <ul aria-label={`${parent.name} sub-categories`}>
            {data.groups.map((g) => (
              <SubCategoryRow key={g.key} group={g} parent={parent} range={range} />
            ))}
          </ul>
        )}
      </QueryState>
    </div>
  );
}

function SubCategoryRow({ group, parent, range }: { group: SpendingGroup; parent: SpendingGroup; range: DayRange }) {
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
          <span className="w-[8.5rem] shrink-0" />
        ) : (
          <ViewTransactions
            to={transactionsLink({ category: group.key, start: range.start, end: range.end })}
            what={name}
          />
        )}
      </div>
      {open && <SubCategories parent={group} range={range} />}
    </li>
  );
}

function CategoryRow({
  group,
  grandTotal,
  previous,
  previousName,
  range,
}: {
  group: SpendingGroup;
  grandTotal: string;
  previous: SpendingSummary | undefined;
  previousName: string;
  range: DayRange;
}) {
  const [open, setOpen] = useState(false);
  const transactionsLink = useSpendingTransactionsLink();
  const before = previousTotal(previous, group.key);
  return (
    <li className="border-t border-border">
      <GroupRow
        name={group.name}
        toggle={group.has_children ? { open, onToggle: () => setOpen(!open) } : undefined}
        total={group.total}
        grandTotal={grandTotal}
        change={before === null ? null : changeText(group.total, before, previousName)}
        link={transactionsLink({ category: group.key, start: range.start, end: range.end })}
      />
      {open && <SubCategories parent={group} range={range} />}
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

function Categories({ range, previous, previousName }: { range: DayRange; previous: DayRange; previousName: string }) {
  const summary = useFilteredSpendingSummary({
    group_by: "category",
    rollup: true,
    start: range.start,
    end: range.end,
    limit: CATEGORY_LIMIT,
  });
  const before = useFilteredSpendingSummary({
    group_by: "category",
    rollup: true,
    start: previous.start,
    end: previous.end,
    limit: CATEGORY_LIMIT,
  });
  return (
    <QueryState
      query={summary}
      what="spending by category"
      isEmpty={noGroups}
      empty={<p className="border-t border-border pt-4 text-sm text-muted-foreground">No spending in this period.</p>}
    >
      {(data) => (
        <>
          <ul aria-label="Spending by category">
            {data.groups.map((g) => (
              <CategoryRow
                key={g.key}
                group={g}
                grandTotal={data.grand_total}
                previous={before.data}
                previousName={previousName}
                range={range}
              />
            ))}
          </ul>
          <TotalRow total={data.grand_total} range={range} />
        </>
      )}
    </QueryState>
  );
}

function Payees({ range, previous, previousName }: { range: DayRange; previous: DayRange; previousName: string }) {
  const transactionsLink = useSpendingTransactionsLink();
  const summary = useFilteredSpendingSummary({
    group_by: "payee",
    start: range.start,
    end: range.end,
    limit: PAYEE_LIMIT,
  });
  // The previous period's list is asked for at the route's largest limit, so
  // most listed payees find their earlier total.
  const before = useFilteredSpendingSummary({ group_by: "payee", start: previous.start, end: previous.end, limit: 200 });
  return (
    <QueryState
      query={summary}
      what="spending by payee"
      isEmpty={noGroups}
      empty={<p className="border-t border-border pt-4 text-sm text-muted-foreground">No spending in this period.</p>}
    >
      {(data) => {
        const more = data.group_count - data.groups.length;
        return (
          <>
            <ul aria-label="Spending by payee">
              {data.groups.map((g) => {
                const none = g.key === NO_PAYEE;
                const name = none ? "No payee" : g.name;
                const earlier = previousTotal(before.data, g.key);
                return (
                  <li key={g.key} className="border-t border-border">
                    <GroupRow
                      name={name}
                      total={g.total}
                      grandTotal={data.grand_total}
                      change={earlier === null ? null : changeText(g.total, earlier, previousName)}
                      link={none ? null : transactionsLink({ payee: g.key, start: range.start, end: range.end })}
                    />
                  </li>
                );
              })}
            </ul>
            {data.truncated && more > 0 && (
              <p className="border-t border-border py-3 text-sm text-muted-foreground">
                The {data.groups.length} largest payees are shown; {more} more {more === 1 ? "is" : "are"} in the
                total.
              </p>
            )}
            <TotalRow total={data.grand_total} range={range} />
          </>
        );
      }}
    </QueryState>
  );
}

/** Where it went (#828): the period's spending by top-level category (each
 * opening in place) or by payee, largest first. */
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
        {view === "payees" ? (
          <Payees range={range} previous={previous} previousName={previousName} />
        ) : (
          <Categories range={range} previous={previous} previousName={previousName} />
        )}
      </section>
    </Card>
  );
}
