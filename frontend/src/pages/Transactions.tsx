import { useAgentPageFilters } from "../agent-ui/AgentProvider";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Plus, Search, X } from "lucide-react";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { categoriesQuery, accountNamesQuery, usePathNames } from "../lib/names";
import { postingAccountsQuery, readPostingAccounts, writePostingAccounts } from "../lib/postingAccounts";
import { keepWhileSorting, nextOrder, orderQuery, readOrder, writeOrder } from "../lib/registerSort";
import { STATUS_QUERY, statusFromParam, statusToParam, type RegisterStatus } from "../lib/registerViews";
import { acrossAccountsRow } from "../lib/transfers";
import { useTagNamed } from "../lib/tags";
import { useDebouncedValue } from "../lib/useDebouncedValue";
import { cn } from "../lib/utils";
import { Explainer } from "../components/Tooltip";
import { Button, Card, Input } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { PostingAccountFilters } from "../components/PostingAccountFilters";
import { QueryState } from "../components/QueryState";
import { SearchHelp } from "../components/SearchHelp";
import { TagOptions } from "../components/TagLabels";
import { AddTransaction } from "../components/register/AddTransaction";
import { RegisterTable } from "../components/register/RegisterTable";
import { SelectButton, SelectionLine, useRowSelection } from "../components/register/Selection";

type AccountOut = components["schemas"]["AccountOut"];
type TransactionOut = components["schemas"]["TransactionOut"];

const PAGE_SIZE = 50;
// As the register's box: one search once typing pauses (#141).
const SEARCH_DEBOUNCE_MS = 250;
/** The tag menu's value for the rows no tag covers: never a tag's id. */
const NO_TAG = "untagged";
const controlClass = "h-9 rounded-md border border-border bg-card px-2 text-sm";

// The status filter is the register's views as one select (#1186,
// lib/registerViews.ts): the address carries the API's own value
// (`status=unmatched`), so a link reads the same here and in a register.

/** The address keys this page reads; every filter lives in the address so a
 * view can be bookmarked and linked (the Spending page links here, #828). */
type Filter = "q" | "account" | "category" | "tag" | "untagged" | "payee" | "status" | "start" | "end" | "needs_review";

/** "Dining" under "Food" reads "  Dining": a category's depth below its
 * top level, as indentation in a native select. */
function indented(path: string, name: string) {
  const depth = Math.max(0, path.split(".").length - 2);
  return `${"  ".repeat(depth)}${name}`;
}

/** Every transaction across every account (#825, replacing Search, #141):
 * the latest rows first without needing a search, the register's table and
 * editing with an Account column in place of the running balance. */
export default function Transactions() {
  const [params, setParams] = useSearchParams();
  const names = usePathNames();
  const accounts = useQuery(accountNamesQuery);
  const categories = useQuery(categoriesQuery);

  const account = params.get("account") ?? "";
  const category = params.get("category") ?? "";
  const tag = params.get("tag") ?? "";
  // The rows behind "No tag" in Spending; a tag in the address wins.
  const untagged = !tag && params.get("untagged") === "true";
  const payee = params.get("payee") ?? "";
  const statusFilter = statusFromParam(params.get("status"));
  const start = params.get("start") ?? "";
  const end = params.get("end") ?? "";
  const reviewOnly = params.get("needs_review") === "true";
  const postingAccounts = readPostingAccounts(params);
  const accountQuery = postingAccountsQuery(postingAccounts);
  const offset = Math.max(0, Number(params.get("offset") ?? "0") || 0);
  const order = readOrder(params);

  const [adding, setAdding] = useState(false);
  const [addAccountId, setAddAccountId] = useState("");
  const [saved, setSaved] = useState<string | null>(null);

  /** Change filters in the address; any change starts again at page 1. */
  const update = (changes: Partial<Record<Filter, string>>) => {
    setSaved(null);
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete("offset");
        for (const [key, value] of Object.entries(changes)) {
          if (value) next.set(key, value);
          else next.delete(key);
        }
        return next;
      },
      { replace: true },
    );
  };

  // The search box: typed text is local, the address follows once typing
  // pauses. A query the address brings from elsewhere (the sidebar's search
  // box while this page is open, #818) replaces the typed one.
  const urlQ = params.get("q") ?? "";
  const [q, setQ] = useState(urlQ);
  const searchQ = useDebouncedValue(q.trim(), SEARCH_DEBOUNCE_MS);
  const [seenUrlQ, setSeenUrlQ] = useState(urlQ);
  if (urlQ !== seenUrlQ) {
    setSeenUrlQ(urlQ);
    if (urlQ !== searchQ) setQ(urlQ);
  }
  // Only a change of the typed query is written back: an address changed
  // from outside must not be overwritten with the old query.
  const writtenQ = useRef(searchQ);
  useEffect(() => {
    if (searchQ === writtenQ.current) return;
    writtenQ.current = searchQ;
    if (searchQ !== (params.get("q") ?? "")) update({ q: searchQ });
    // `update` is rebuilt every render; only the typed query triggers this.
  }, [searchQ]);
  // The query sent is the address's: it is what the person sees bookmarked.
  const sentQ = urlQ.trim();

  // A link may name the tag in place of its id; the API takes either.
  const { tag: chosenTag } = useTagNamed(tag);
  const agentFilters = {
    status: statusFilter,
    ...(sentQ ? { q: sentQ } : {}),
    ...(account ? { account } : {}),
    ...(category ? { category } : {}),
    ...(tag ? { tag: chosenTag?.name ?? tag } : {}),
    ...(untagged ? { untagged } : {}),
    ...(payee ? { payee } : {}),
    ...(start ? { start } : {}),
    ...(end ? { end } : {}),
    ...(reviewOnly ? { needs_review: true } : {}),
    ...accountQuery,
    ...orderQuery(order),
  };
  useAgentPageFilters(agentFilters);
  // The rows this view lists, whatever the page: the list and Select All's
  // total (#1590) both ask for exactly these.
  const filters = {
    ...accountQuery,
    status: STATUS_QUERY[statusFilter],
    ...(sentQ ? { q: sentQ } : {}),
    ...(account ? { account } : {}),
    ...(category ? { category } : {}),
    ...(tag ? { tag } : {}),
    ...(untagged ? { untagged } : {}),
    ...(payee ? { payee } : {}),
    ...(start ? { start } : {}),
    ...(end ? { end } : {}),
    ...(reviewOnly ? { needs_review: true } : {}),
  };
  const selection = useRowSelection(filters);
  const listKey = ["transactions", "list", sentQ, account, category, tag, untagged, payee, statusFilter, start, end, reviewOnly, accountQuery, offset, order];
  const page = useQuery({
    queryKey: listKey,
    placeholderData: keepWhileSorting(listKey),
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: {
          query: { ...filters, ...orderQuery(order), register_view: "annotated", limit: PAGE_SIZE, offset },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  // The "Needs review" toggle's count across every account (or the chosen
  // one), by the same predicate as the filter.
  const reviewCount = useQuery({
    queryKey: ["transactions", "review-count", account, accountQuery],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: {
          query: { ...accountQuery, status: ["pending", "posted"], needs_review: true, limit: 1, ...(account ? { account } : {}) },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data?.total ?? 0;
    },
  });

  const realAccounts = useMemo(
    () =>
      (accounts.data ?? [])
        .filter((a) => !a.is_virtual)
        .sort((a, b) => a.name.localeCompare(b.name)),
    [accounts.data],
  );
  // An account that takes a hand entry, as the register: open and real.
  const openAccounts = realAccounts.filter((a) => !a.closed_at);
  const chosenAccount = realAccounts.find((a) => a.id === account || a.path === account);
  const addAccount: AccountOut | undefined =
    openAccounts.find((a) => a.id === addAccountId) ??
    (chosenAccount && !chosenAccount.closed_at ? chosenAccount : undefined);
  const categoryOptions = useMemo(() => {
    const list = (categories.data ?? []).map((c) => ({ path: c.path, label: indented(c.path, c.name) }));
    // A category the address names that the list lacks (a top level such as
    // "expenses" from the Spending page, or one still loading) stays chosen.
    if (category && !list.some((c) => c.path === category)) list.unshift({ path: category, label: names(category) });
    return list;
  }, [categories.data, category, names]);

  // Read without `account`, a transfer comes from its outgoing side with a
  // positive amount: show it under that account as money out (#826
  // follow-up). With an account chosen the API answers from that account's
  // side, as in its register, and the rows are already signed for it.
  const prepare = account
    ? undefined
    : (t: TransactionOut): TransactionOut => ({ ...t, amount: acrossAccountsRow(t, names).amount ?? t.amount });

  const total = page.data?.total ?? 0;
  const shown = page.data?.items.length ?? 0;
  const reviews = reviewCount.data ?? 0;
  const goTo = (next: number) =>
    setParams(
      (current) => {
        const p = new URLSearchParams(current);
        if (next > 0) p.set("offset", String(next));
        else p.delete("offset");
        return p;
      },
    );

  return (
    <div className="space-y-6">
      <PageHeader title="Transactions" subtitle="Every account." />
      <Card role="region" aria-label="Transactions" className="p-0 sm:p-0">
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
                onChange={(e) => setQ(e.target.value)}
              />
            </div>
            <SearchHelp />
          </div>
          <select
            className={controlClass}
            aria-label="Account"
            value={chosenAccount?.id ?? account}
            onChange={(e) => update({ account: e.target.value })}
          >
            <option value="">All accounts</option>
            {account && !chosenAccount && <option value={account}>{names(account)}</option>}
            {realAccounts.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
                {a.closed_at ? " (closed)" : ""}
              </option>
            ))}
          </select>
          {Object.keys(postingAccounts).length > 0 && (
            <PostingAccountFilters
              filters={postingAccounts}
              onChange={(filters) => setParams((current) => {
                const next = new URLSearchParams(current);
                next.delete("offset");
                writePostingAccounts(next, filters);
                return next;
              }, { replace: true })}
            />
          )}
          <select
            className={cn(controlClass, "max-w-56")}
            aria-label="Category"
            value={category}
            onChange={(e) => update({ category: e.target.value })}
          >
            <option value="">All categories</option>
            {categoryOptions.map((c) => (
              <option key={c.path} value={c.path}>
                {c.label}
              </option>
            ))}
          </select>
          <select
            className={cn(controlClass, "max-w-56")}
            aria-label="Tag"
            value={untagged ? NO_TAG : chosenTag?.id ?? tag}
            onChange={({ target: { value } }) =>
              update(value === NO_TAG ? { tag: "", untagged: "true" } : { tag: value, untagged: "" })
            }
          >
            <option value="">All tags</option>
            <option value={NO_TAG}>No tag</option>
            <TagOptions value={chosenTag?.id ?? tag} />
          </select>
          <select
            className={controlClass}
            aria-label="Transaction status"
            value={statusFilter}
            onChange={(e) => update({ status: statusToParam(e.target.value as RegisterStatus) })}
          >
            <option value="all">All activity</option>
            <option value="posted">Posted only</option>
            <option value="pending">Pending only</option>
            <option value="unmatched">Not cleared</option>
            <option value="upcoming">Upcoming</option>
          </select>
          <div role="group" aria-label="Dates" className="flex flex-col items-center gap-1 min-[420px]:flex-row">
            <Input
              type="date"
              className="w-42"
              aria-label="Start date"
              value={start}
              onChange={(e) => update({ start: e.target.value })}
            />
            <span aria-hidden="true" className="hidden text-muted-foreground min-[420px]:inline">
              –
            </span>
            <Input
              type="date"
              className="w-42"
              aria-label="End date"
              value={end}
              onChange={(e) => update({ end: e.target.value })}
            />
          </div>
          <Explainer name="Needs review" body="A bank transaction with no category, or a reconciliation adjustment nobody has explained or accepted.">
            <Button
              type="button"
              variant="outline"
              aria-pressed={reviewOnly}
              className={cn(reviewOnly && "border-primary bg-primary/10")}
              onClick={() => update({ needs_review: reviewOnly ? "" : "true" })}
            >
              Needs review
              {reviews > 0 && (
                <span className="rounded-full bg-warning-soft px-1.5 text-xs font-semibold text-warning">
                  {reviews}
                  <span className="sr-only"> rows</span>
                </span>
              )}
            </Button>
          </Explainer>
          <SelectButton selection={selection} />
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
        </div>
        {payee && (
          // The Spending page links a payee's rows here (#828); there is no
          // payee control, so the filter shows here with a button that clears it.
          <div className="flex items-center gap-2 border-b border-border px-4 py-2 text-sm sm:px-6">
            <span className="text-muted-foreground">Payee:</span>
            <span className="font-medium">{payee}</span>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              aria-label={`Clear the payee filter ${payee}`}
              onClick={() => update({ payee: "" })}
            >
              <X aria-hidden="true" className="h-4 w-4" />
            </Button>
          </div>
        )}
        {adding && (
          <div className="border-b border-border bg-background">
            <label className="flex flex-wrap items-center gap-2 px-4 pt-4 text-xs text-muted-foreground sm:px-6">
              Add to account
              <select
                className={controlClass}
                value={addAccount?.id ?? ""}
                onChange={(e) => setAddAccountId(e.target.value)}
              >
                <option value="" disabled>
                  Choose an account
                </option>
                {openAccounts.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name}
                  </option>
                ))}
              </select>
            </label>
            {addAccount ? (
              <AddTransaction
                key={addAccount.id}
                account={addAccount}
                onCancel={() => setAdding(false)}
                onDone={(waiting, _ahead, transfer) => {
                  setAdding(false);
                  setSaved(
                    waiting
                      ? (transfer ? "Saved. It stays out of the balance until it matches the bank's transaction." : "Saved. It counts from its date and remains not cleared until it matches.")
                      : "Saved.",
                  );
                }}
              />
            ) : (
              <p className="px-4 py-3 text-sm text-muted-foreground sm:px-6">
                Choose the account the transaction belongs to.
              </p>
            )}
          </div>
        )}
        {saved && (
          <p role="status" className="border-b border-border px-4 py-2 text-sm text-muted-foreground sm:px-6">
            {saved}
          </p>
        )}
        {selection.on && <SelectionLine selection={selection} total={page.data?.total ?? undefined} />}
        <QueryState
            query={page}
            what="transactions"
            empty={
              <p className="px-4 py-6 text-sm text-muted-foreground sm:px-6">
                No transactions match.
                {page.data?.did_you_mean && (
                  <>
                    {" "}
                    Did you mean{" "}
                    <button
                      type="button"
                      className="font-medium text-primary underline"
                      onClick={() => {
                        const suggestion = page.data?.did_you_mean ?? "";
                        setQ(suggestion);
                        writtenQ.current = suggestion;
                        update({ q: suggestion });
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
                prepare={prepare}
                agentFilters={agentFilters}
                selection={selection.on ? selection : undefined}
                sorting={{
                  order,
                  loading: page.isPlaceholderData,
                  by: (sort) =>
                    setParams(
                      (current) => {
                        const next = new URLSearchParams(current);
                        next.delete("offset");
                        writeOrder(next, nextOrder(order, sort));
                        return next;
                      },
                      { replace: true },
                    ),
                }}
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
            <Button size="sm" variant="outline" disabled={offset === 0} onClick={() => goTo(Math.max(0, offset - PAGE_SIZE))}>
              Previous
            </Button>
            <Button size="sm" variant="outline" disabled={offset + PAGE_SIZE >= total} onClick={() => goTo(offset + PAGE_SIZE)}>
              Next
            </Button>
          </span>
        </div>
      </Card>
    </div>
  );
}
