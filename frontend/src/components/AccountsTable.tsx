import { Pickable } from "../agent-ui/Pickable";
import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatMoney, sumMoney } from "../lib/money";
import {
  ACCOUNT_GROUPS,
  INVESTMENT_GROUPS,
  INVESTMENT_GROUP_LABELS,
  OTHER_ACCOUNT_GROUP,
  accountGroupOf,
  type AccountGroupKey,
} from "../lib/labels";
import { providerName } from "../lib/feedProviders";
import { cn } from "../lib/utils";
import { Badge, Table, Td, Th } from "./ui";
import { LastSynced } from "./AccountFields";
import { FavoriteMark, TypeIcon } from "./AccountIcon";
import { connectionsQuery } from "./SyncNow";

type AccountOut = components["schemas"]["AccountOut"];

/** The ledger accounts with balances (GET /accounts), shared by the Accounts
 * page, the Dashboard's summary (#542) and the sidebar's accounts list
 * (#818): one query key, so they all read one cache. Hidden and closed accounts load only when asked for. */
export function useAccounts({ showHidden = false, showClosed = false } = {}) {
  return useQuery({
    queryKey: ["accounts", showHidden, showClosed],
    queryFn: async () => {
      // A failed load must not read as "No accounts yet".
      const { data, error } = await api.GET("/accounts", {
        params: {
          query: {
            include_balances: true,
            include_hidden: showHidden,
            include_closed: showClosed,
          },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
}

export const NO_ACCOUNTS = "No accounts yet — connect a feed or create accounts via the API.";


type Rows = {
  rows: AccountOut[];
  /** The exact sum of the rows' balances, or null when they mix currencies
   * (adding dollars to euros would be a number nobody holds). */
  subtotal: string | null;
  currency: string;
};

/** Investment accounts under one of their groups (#1343). */
export type AccountSubgroup = Rows & { key: string; label: string };

export type AccountGroup = Rows & {
  key: AccountGroupKey;
  label: string;
  /** Investments only, when its accounts span more than one group:
   * Brokerage, Retirement, Other, in that order, each with its subtotal. */
  subgroups?: AccountSubgroup[];
};

function rowsOf(members: AccountOut[]): Rows {
  const currencies = new Set(members.map((a) => a.currency.trim().toUpperCase()));
  return {
    rows: members,
    subtotal: currencies.size <= 1 ? sumMoney(members.map((a) => a.balance)) : null,
    currency: members[0]?.currency ?? "USD",
  };
}

/** Investment accounts by their group (decision 336), empty groups dropped;
 * undefined when they all sit in one, which then needs no sub-heading. */
function investmentSubgroups(members: AccountOut[]): AccountSubgroup[] | undefined {
  const groups = INVESTMENT_GROUPS.map((key) => ({
    key,
    label: INVESTMENT_GROUP_LABELS[key],
    ...rowsOf(members.filter((a) => (a.investment_group ?? "brokerage") === key)),
  })).filter((g) => g.rows.length > 0);
  return groups.length > 1 ? groups : undefined;
}

/** The household's favorites by name, then the rest as they came. */
function favoritesFirst(rows: AccountOut[]): AccountOut[] {
  return [
    ...rows.filter((a) => a.favorite_at).sort((a, b) => a.name.localeCompare(b.name)),
    ...rows.filter((a) => !a.favorite_at),
  ];
}

/** Rows into the Dashboard's groups (#593), in display order, empty groups
 * dropped. Every row lands in exactly one group, favorites first (#1580,
 * decision 428) and then the API's order inside it; Investments' rows follow
 * its sub-groups' order when it has them, each with its favorites first. */
export function groupAccounts(accounts: AccountOut[]): AccountGroup[] {
  const defs = [...ACCOUNT_GROUPS, OTHER_ACCOUNT_GROUP];
  const rows = favoritesFirst(accounts);
  return defs
    .map((def) => {
      const members = rows.filter((a) => accountGroupOf(a.type) === def.key);
      const subgroups = def.key === "investments" ? investmentSubgroups(members) : undefined;
      return {
        key: def.key,
        label: def.label,
        ...rowsOf(subgroups ? subgroups.flatMap((g) => g.rows) : members),
        subtotal: rowsOf(members).subtotal,
        ...(subgroups ? { subgroups } : {}),
      };
    })
    .filter((g) => g.rows.length > 0);
}

export type GroupedAccountsVariant = "summary" | "detailed";

/** Where each page remembers its collapsed groups: the Dashboard and the
 * Accounts page fold independently (#617). */
export const COLLAPSED_GROUPS_KEYS: Record<GroupedAccountsVariant, string> = {
  summary: "purser.dashboard.collapsedGroups",
  detailed: "purser.accounts.collapsedGroups",
};

/** The groups this browser collapsed: a per-viewer convenience, so a
 * blocked or empty store just means every group starts open. */
function readCollapsed(storageKey: string): Set<string> {
  try {
    const raw = window.localStorage.getItem(storageKey);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return new Set(Array.isArray(parsed) ? parsed.filter((k) => typeof k === "string") : []);
  } catch {
    return new Set();
  }
}

function writeCollapsed(storageKey: string, keys: Set<string>) {
  try {
    window.localStorage.setItem(storageKey, JSON.stringify([...keys]));
  } catch {
    // Storage unavailable (private window, blocked site data): state stays in memory.
  }
}

/** The groups collapsed under `storageKey` and a toggle that remembers the
 * change: the Dashboard, the Accounts page and the sidebar (#818) each keep
 * their own. */
export function useCollapsedGroups(storageKey: string) {
  const [collapsed, setCollapsed] = useState<Set<string>>(() => readCollapsed(storageKey));
  const toggle = (key: string) =>
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      writeCollapsed(storageKey, next);
      return next;
    });
  return [collapsed, toggle] as const;
}

/** Accounts grouped by kind with a subtotal per group (#593): Banking,
 * Credit cards, Investments, Property, Loans. A group's header toggles its
 * rows; the subtotal stays visible while collapsed, so a folded group still
 * reads as one line of the balance sheet, and it sums exactly the rows given.
 *
 * Two variants share the groups and the rendering (#617):
 * - `summary` (the Dashboard): name and balance, a secured asset's equity
 *   under its name.
 * - `detailed` (the Accounts page): adds the hidden and closed badges, the
 *   storage path as a quiet second line (#541), and where the transactions
 *   come from in the two fields the account page uses, Synced through and
 *   Last synced (#1489).
 * A favorite has a star before its name in both (#1580).
 * The type icon names the type on hover in both (#1489): no Type column. 
 * Each variant remembers its collapsed groups under its own storage key. */
export function GroupedAccountsTable({
  rows,
  variant = "summary",
}: {
  rows: AccountOut[];
  variant?: GroupedAccountsVariant;
}) {
  const detailed = variant === "detailed";
  const [collapsed, toggle] = useCollapsedGroups(COLLAPSED_GROUPS_KEYS[variant]);
  const connections = useQuery({ ...connectionsQuery, enabled: detailed && rows.some((a) => a.connection_id) });
  const lastFetch = (a: AccountOut) => connections.data?.find((c) => c.id === a.connection_id);
  const groups = groupAccounts(rows);
  const renderRow = (a: AccountOut) => (
    <Pickable key={a.id} anchor={{ kind: "account", account_id: a.id }} label={`Account · ${a.name}`}>
    <tr className="hover:bg-muted/50">
      <Td>
        <span className="flex flex-wrap items-center gap-2 pl-2">
          <span className="flex text-muted-foreground">
            <TypeIcon type={a.type} kind={a.asset?.kind} />
          </span>
          {a.favorite_at && <FavoriteMark />}
          <Link to={`/accounts/${a.id}`} className="min-w-0 break-words font-semibold hover:underline">
            {a.name}
          </Link>
          {detailed && a.hidden_at && <Badge>hidden</Badge>}
          {detailed && a.closed_at && <Badge variant="amber">closed</Badge>}
        </span>
        {detailed ? (
          <div className="pl-8 font-mono text-xs text-muted-foreground">{a.path}</div>
        ) : (
          a.secured_loan_ids.length > 0 &&
          a.equity != null && (
            <div className="pl-8 text-xs text-muted-foreground">
              Equity {formatMoney(a.equity, { currency: a.currency })}
            </div>
          )
        )}
      </Td>
      {detailed && (
        <>
          <Td className="text-sm">{a.feed_provider ? providerName(a.feed_provider) : "Entered by hand"}</Td>
          <Td className="text-sm">
            {a.connection_id && connections.data && <LastSynced at={lastFetch(a)?.last_fetch_at} />}
          </Td>
        </>
      )}
      <Td className="whitespace-nowrap text-right tabular-nums">{formatMoney(a.balance, { currency: a.currency })}</Td>
    </tr>
    </Pickable>
  );

  return (
    <Table>
      <thead>
        <tr>
          <Th>Account</Th>
          {detailed && (
            <>
              <Th>Synced through</Th>
              <Th>Last synced</Th>
            </>
          )}
          <Th className="text-right">Balance</Th>
        </tr>
      </thead>
      {groups.map((g) => {
        const open = !collapsed.has(g.key);
        return (
          <tbody key={g.key} aria-label={g.label}>
            <tr className="bg-muted/40">
              <Td className="py-1.5" colSpan={detailed ? 3 : undefined}>
                <button
                  type="button"
                  aria-expanded={open}
                  onClick={() => toggle(g.key)}
                  className="group flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground hover:text-foreground"
                >
                  <ChevronRight
                    aria-hidden="true"
                    className={cn("h-3.5 w-3.5 transition-transform duration-200", open && "rotate-90")}
                  />
                  {g.label}
                  <span className="font-normal normal-case tracking-normal">· {g.rows.length}</span>
                </button>
              </Td>
              <Td className="py-1.5 text-right text-xs font-semibold tabular-nums text-foreground">
                {g.subtotal == null ? "Mixed currencies" : formatMoney(g.subtotal, { currency: g.currency })}
              </Td>
            </tr>
            {open &&
              (g.subgroups
                ? g.subgroups.flatMap((sub) => [
                    <tr key={`sub-${sub.key}`}>
                      <Th scope="rowgroup" className="py-1 pl-6 text-xs font-medium normal-case text-muted-foreground" colSpan={detailed ? 3 : undefined}>
                        {sub.label}
                      </Th>
                      <Td className="py-1 text-right text-xs tabular-nums text-muted-foreground">
                        {sub.subtotal == null ? "Mixed currencies" : formatMoney(sub.subtotal, { currency: sub.currency })}
                      </Td>
                    </tr>,
                    ...sub.rows.map(renderRow),
                  ])
                : g.rows.map(renderRow))}
          </tbody>
        );
      })}
    </Table>
  );
}
