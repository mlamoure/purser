/* The register's header (#124, restyled in #824): a breadcrumb, the name, one
 * line saying what the account is (its type, where its transactions come
 * from, "Transactions: <provider>" with when it last synced or "Manual
 * account", a brokerage account's holdings source, its minimum balance;
 * #1186, decision 229) with "Sync now" beside it and the sync's result line
 * under it (#1203), the balance with how it is
 * computed, and "Account options": rename, the minimum balance, a card's
 * statement closing day, a brokerage account's holdings source and its
 * switches, the bank feed's sign setting, hide or unhide, close or reopen.
 * Each option opens its editor in a panel under the header. */

import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { FLOOR_TYPES, invalidateBalanceChart } from "../../lib/accountChart";
import { providerName } from "../../lib/feedProviders";
import { accountTypeLabel } from "../../lib/labels";
import { formatMoney, moneyEditText, moneySign, negateMoney } from "../../lib/money";
import { categoriesQuery, namesFrom } from "../../lib/names";
import { relativeTime } from "../../lib/relativeTime";
import { useDocumentTitle } from "../../lib/useDocumentTitle";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { cn } from "../../lib/utils";
import { AccountIcon, assetKindLabel } from "../AccountIcon";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "../Menu";
import { QueryState } from "../QueryState";
import { SyncNowButton, SyncResult, connectionScope, connectionsQuery, isLive, useSyncNow } from "../SyncNow";
import { Badge, Button, Card, ErrorText, Input } from "../ui";

type AccountOut = components["schemas"]["AccountOut"];

const selectClass = "h-9 rounded-md border border-border bg-card px-2 text-sm";

// A decimal string with at most 4 places (NUMERIC(20,4)); the server checks too.
const FLOOR_PATTERN = /^-?\d{1,16}(\.\d{1,4})?$/;

type Editor = "rename" | "floor" | "close-day" | "holdings" | "feed" | "close" | null;

/** "Checking account", "Credit card", "Home" (an asset's kind). */
function accountKind(account: AccountOut): string {
  if (account.type === "property") return assetKindLabel(account.asset?.kind);
  const label = accountTypeLabel(account.type);
  return ["checking", "savings", "cash", "brokerage"].includes(account.type) ? `${label} account` : label;
}

/** The connection that fills the account, once GET /connections answers;
 * null for a manual account. Read only for an account a connection fills. */
function useFeedConnection(account: AccountOut | undefined) {
  const connectionId = account?.connection_id ?? null;
  const connections = useQuery({ ...connectionsQuery, enabled: !!connectionId });
  if (!connectionId) return null;
  return connections.data?.find((c) => c.id === connectionId) ?? null;
}

export function AccountHeader({ account }: { account: AccountOut | undefined }) {
  const qc = useQueryClient();
  const isAdmin = useIsAdmin();
  useDocumentTitle(account?.name ?? "Account");
  const [editor, setEditor] = useState<Editor>(null);
  // The panels' switches say what they do as help text under them (#1114).
  const helpId = useId();
  const [error, setError] = useState<string | null>(null);
  const connection = useFeedConnection(account);
  // When the feed last fetched: "synced 2 hours ago", or nothing when it never has.
  const ago = relativeTime(connection?.last_fetch_at);
  const synced = ago ? `synced ${ago}` : null;
  // Sync now (#1203): the account's connection, while the account is open
  // and the connection not removed. It syncs every account the connection
  // fills, which its hint says.
  const sync = useSyncNow(connection);
  // `?feed_settings=1` (a sign change's link, #638) opens the account's feed
  // settings and marks them.
  const [params] = useSearchParams();
  const feedSettingsAsked = params.get("feed_settings") === "1";
  const feedSettingsShown = !!account?.connection_id && isAdmin && !account?.closed_at;
  useEffect(() => {
    if (feedSettingsAsked && feedSettingsShown) setEditor("feed");
  }, [feedSettingsAsked, feedSettingsShown]);
  // Scroll once the panel has rendered (the setting exists only then), once.
  const scrolledToFeed = useRef(false);
  useEffect(() => {
    if (editor === "feed" && feedSettingsAsked && !scrolledToFeed.current) {
      scrolledToFeed.current = true;
      document.getElementById("feed-settings")?.scrollIntoView?.({ block: "center" });
    }
  }, [editor, feedSettingsAsked]);

  // Focus: a panel takes it when it opens (its first control), and "Account
  // options" gets it back when the panel closes. The menu traps focus while
  // it is open, so the panel takes it as the menu closes, in place of the
  // menu's own return to its button.
  const optionsButton = useRef<HTMLButtonElement>(null);
  const panels = useRef<HTMLElement>(null);
  const openingPanel = useRef(false);
  const hadEditor = useRef(false);
  useEffect(() => {
    if (editor) hadEditor.current = true;
    else if (hadEditor.current) {
      hadEditor.current = false;
      optionsButton.current?.focus();
    }
  }, [editor]);

  const invalidate = () => {
    if (account) qc.invalidateQueries({ queryKey: ["account", account.id] });
    qc.invalidateQueries({ queryKey: ["accounts"] });
    // A new floor or a closed account changes the Balance card's forecast.
    invalidateBalanceChart(qc);
  };
  const patch = useMutation({
    mutationFn: async (body: components["schemas"]["AccountUpdate"]) => {
      const { error: err } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: account!.id } },
        body,
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: (_data, body) => {
      setError(null);
      invalidate();
      if ("holdings_source" in body && account) qc.invalidateQueries({ queryKey: ["positions", account.id] });
    },
    onError: (e) => setError(e.message),
  });
  const reopen = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/accounts/{account_id}/reopen", {
        params: { path: { account_id: account!.id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: invalidate,
    onError: (e) => setError(e.message),
  });

  if (!account) return <h1 className="text-2xl font-semibold tracking-tight">…</h1>;
  const closed = !!account.closed_at;
  const hidden = !!account.hidden_at;
  const done = () => {
    setEditor(null);
    setError(null);
    invalidate();
  };
  const choose = (next: Editor) => {
    setError(null);
    openingPanel.current = true;
    setEditor(next);
  };

  const brokerage = account.type === "brokerage";
  // The provider that fills the account, by name; null for a manual account.
  const provider = account.feed_provider ? providerName(account.feed_provider) : null;
  const facts = [accountKind(account)];
  // Where the transactions come from (#1186): the feed's provider, or nobody.
  facts.push(provider ? `Transactions: ${provider}${synced ? `, ${synced}` : ""}` : "Manual account");
  // A brokerage account's holdings have their own source: the same feed, or
  // entered in Purser.
  if (brokerage && account.holdings_source === "manual") facts.push("Holdings: entered in Purser");
  else if (brokerage && provider) facts.push(`Holdings: ${provider}`);
  if (FLOOR_TYPES.has(account.type))
    facts.push(
      account.min_balance != null
        ? `minimum balance ${formatMoney(account.min_balance, { currency: account.currency })}`
        : "no minimum balance set",
    );
  if (account.type === "credit_card" && account.statement_close_day != null)
    facts.push(`statement closes on day ${account.statement_close_day}`);

  // The holdings switch names the feed: the account's provider, SimpleFIN
  // when it has none yet.
  const feedName = provider ?? providerName("simplefin");
  const holdingsOptions = brokerage && !closed && (isAdmin || account.holdings_source === "feed");
  const syncable = !!connection && isLive(connection) && !closed;

  return (
    <header ref={panels} className="space-y-2.5">
      <nav aria-label="Breadcrumb" className="flex gap-1.5 text-[13px] text-muted-foreground">
        <Link to="/accounts" className="hover:text-foreground hover:underline">
          Accounts
        </Link>
        <span aria-hidden="true">›</span>
        <span aria-current="page">{account.name}</span>
      </nav>
      <div className="flex flex-wrap items-end justify-between gap-x-6 gap-y-3">
        <div className="min-w-0 flex-1 basis-72 space-y-1">
          <h1 className="flex flex-wrap items-center gap-2 text-2xl font-semibold tracking-tight">
            <span className="text-muted-foreground">
              <AccountIcon type={account.type} kind={account.asset?.kind} className="h-5 w-5" />
            </span>
            {account.name}
            {hidden && <Badge>hidden</Badge>}
            {closed && <Badge variant="amber">closed</Badge>}
          </h1>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
            <p className="text-[13px] text-muted-foreground">{facts.join(" · ")}</p>
            {syncable && <SyncNowButton sync={sync} connections={[connection]} hint={connectionScope(connection)} />}
          </div>
          {syncable && <SyncResult sync={sync} accountId={account.id} />}
        </div>
        <div className="flex items-end gap-5">
          <div className="text-right">
            <p className="text-xs text-muted-foreground">Balance</p>
            <p className="text-[1.75rem] font-semibold leading-tight tracking-tight">
              {formatMoney(account.balance, { currency: account.currency })}
            </p>
            {account.balance_method === "postings+holdings" && (
              <p className="text-xs text-muted-foreground">
                cash {formatMoney(account.postings_balance, { currency: account.currency })} + holdings
                {account.balance_as_of ? ` as of ${formatDate(account.balance_as_of)}` : ""}
              </p>
            )}
          </div>
          <Menu>
            <MenuTrigger asChild>
              <Button ref={optionsButton} variant="outline" size="sm" className="h-9">
                Account options
                <ChevronDown aria-hidden="true" className="h-3.5 w-3.5 text-muted-foreground" />
              </Button>
            </MenuTrigger>
            <MenuContent
              onCloseAutoFocus={(e) => {
                if (openingPanel.current) {
                  e.preventDefault();
                  firstControl(panels.current)?.focus();
                }
                openingPanel.current = false;
              }}
            >
              {closed ? (
                <MenuItem
                  onSelect={() => {
                    if (window.confirm("Reopen this account? It will accept writes again.")) reopen.mutate();
                  }}
                >
                  Reopen
                </MenuItem>
              ) : (
                <>
                  <MenuItem onSelect={() => choose("rename")}>Rename…</MenuItem>
                  {FLOOR_TYPES.has(account.type) && (
                    <MenuItem onSelect={() => choose("floor")}>
                      {account.min_balance != null ? "Change minimum balance…" : "Set minimum balance…"}
                    </MenuItem>
                  )}
                  {account.type === "credit_card" && (
                    <MenuItem onSelect={() => choose("close-day")}>Statement closing day…</MenuItem>
                  )}
                  {holdingsOptions && <MenuItem onSelect={() => choose("holdings")}>Holdings…</MenuItem>}
                  {feedSettingsShown && <MenuItem onSelect={() => choose("feed")}>Bank feed settings…</MenuItem>}
                  <MenuSeparator />
                  <MenuItem onSelect={() => patch.mutate({ hidden: !hidden })}>{hidden ? "Unhide" : "Hide"}</MenuItem>
                  <MenuItem destructive onSelect={() => choose("close")}>
                    Close…
                  </MenuItem>
                </>
              )}
            </MenuContent>
          </Menu>
        </div>
      </div>

      {editor === "rename" && !closed && (
        <RenamePanel account={account} onDone={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {editor === "floor" && !closed && (
        <FloorEditor account={account} onSaved={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {editor === "close-day" && !closed && (
        <CloseDayEditor account={account} onSaved={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {editor === "holdings" && holdingsOptions && (
        <Panel title="Holdings" onClose={() => setEditor(null)}>
          {isAdmin && (
            <label className="flex items-center gap-2 text-sm text-muted-foreground">
              Holdings
              <select
                aria-label="Holdings source"
                className={selectClass}
                value={account.holdings_source}
                disabled={patch.isPending}
                onChange={(e) => {
                  const next = e.target.value as "feed" | "manual";
                  const message =
                    next === "manual"
                      ? `Enter this account's holdings in Purser? Its ${feedName} snapshots stay as history, and ${feedName} no longer records holdings for it; its cash still syncs. Market data prices the holdings you enter.`
                      : `Take this account's holdings from ${feedName} again? The holdings entered in Purser stay in effect until the first sync after this switch, which replaces them from its date: a position ${feedName} does not report ends there. The positions stay, read-only.`;
                  if (window.confirm(message)) patch.mutate({ holdings_source: next });
                }}
              >
                <option value="feed">from {feedName}</option>
                <option value="manual">entered in Purser</option>
              </select>
            </label>
          )}
          {account.holdings_source === "feed" && (
            <div className="space-y-1">
              <label className="flex items-center gap-2 text-sm text-muted-foreground">
                <input
                  type="checkbox"
                  aria-describedby={`${helpId}-true-up`}
                  checked={account.balance_true_up}
                  disabled={patch.isPending}
                  onChange={(e) => patch.mutate({ balance_true_up: e.target.checked })}
                />
                Keep cash in step with the broker's balance
              </label>
              <p id={`${helpId}-true-up`} className="max-w-prose pl-5 text-xs text-muted-foreground">
                After each sync, Purser compares the balance the broker reported with this account's cash plus the
                holdings from the same sync. When they differ by a cent or more (a buy or sell the broker never sent as
                a row, say), it posts one 'Balance adjustment (invested cash)' entry for the difference, which is
                neither spending nor income. Turning this off stops future adjustments; past ones stay.
              </p>
            </div>
          )}
          {isAdmin && account.holdings_source === "manual" && (
            <div className="space-y-1">
              <label className="flex items-center gap-2 text-sm text-muted-foreground">
                <input
                  type="checkbox"
                  aria-describedby={`${helpId}-cash`}
                  checked={account.feed_balance_is_cash}
                  disabled={patch.isPending}
                  onChange={(e) => patch.mutate({ feed_balance_is_cash: e.target.checked })}
                />
                Feed balance is cash
              </label>
              <p id={`${helpId}-cash`} className="max-w-prose pl-5 text-xs text-muted-foreground">
                The feed's balance for this account is its cash (a cash sweep), not the account's total value. When on,
                each sync compares that balance with the account's transactions and reports drift, like a checking
                account's.
              </p>
            </div>
          )}
        </Panel>
      )}
      {editor === "feed" && feedSettingsShown && (
        <Panel title="Bank feed settings" onClose={() => setEditor(null)} focusFirst>
          {/* The bank sends this account's amounts with the opposite sign
              (§7.1, decision 43): feed configuration, admin only. It applies
              to rows imported from now on; rows already in the register keep
              their sign. */}
          <div className="space-y-1">
            <label
              id="feed-settings"
              className={cn(
                "flex items-center gap-2 text-sm text-muted-foreground",
                feedSettingsAsked && "rounded-md px-1 ring-2 ring-primary ring-offset-2",
              )}
            >
              <input
                type="checkbox"
                aria-describedby={`${helpId}-invert`}
                checked={account.feed_invert}
                disabled={patch.isPending}
                onChange={(e) => {
                  const next = e.target.checked;
                  const message = next
                    ? "Flip the sign of every transaction the bank sends for this account from now on? Transactions already here keep their sign."
                    : "Stop flipping the sign of this account's transactions from now on? Transactions already here keep their sign.";
                  if (window.confirm(message)) patch.mutate({ feed_invert: next });
                }}
              />
              The bank sends amounts with the opposite sign
            </label>
            <p id={`${helpId}-invert`} className="max-w-prose pl-5 text-xs text-muted-foreground">
              Turn on when the bank sends this account's money in as negative and money out as positive. Purser flips the
              sign of every transaction it imports from now on; transactions already in the register keep theirs, so
              correct any that landed backwards.
            </p>
          </div>
        </Panel>
      )}
      {editor === "close" && !closed && (
        <CloseAccountPanel account={account} onDone={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      <ErrorText>{error}</ErrorText>
    </header>
  );
}

/** The first control in a panel's body (past its title and Done). */
function firstControl(within: HTMLElement | null): HTMLElement | null {
  return (
    within?.querySelector("[data-panel-body]")?.querySelector<HTMLElement>("input, select, textarea, button, a[href]") ??
    null
  );
}

/** The panel an account option opens under the header. The option's menu
 * moves focus into it; `focusFirst` also does when it opens without the menu
 * (the feed settings from a link). */
function Panel({
  title,
  onClose,
  focusFirst = false,
  children,
}: {
  title: string;
  onClose?: () => void;
  focusFirst?: boolean;
  children: ReactNode;
}) {
  const card = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (focusFirst) firstControl(card.current)?.focus();
  }, [focusFirst]);
  return (
    <Card ref={card} className="space-y-3 p-4 sm:p-5">
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-sm font-semibold">{title}</h2>
        {onClose && (
          <Button size="sm" variant="ghost" onClick={onClose}>
            Done
          </Button>
        )}
      </div>
      <div data-panel-body className="space-y-3">
        {children}
      </div>
    </Card>
  );
}

function RenamePanel({
  account,
  onDone,
  onCancel,
  onError,
}: {
  account: AccountOut;
  onDone: () => void;
  onCancel: () => void;
  onError: (message: string) => void;
}) {
  const [name, setName] = useState(account.name);
  const rename = useMutation({
    mutationFn: async (next: string) => {
      const { error: err } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: account.id } },
        body: { name: next },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => onError(e.message),
  });
  return (
    <Panel title="Rename">
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          if (name.trim()) rename.mutate(name.trim());
        }}
      >
        <Input
          className="max-w-xs"
          aria-label="Account name"
          autoFocus
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <Button size="sm" type="submit" disabled={!name.trim() || rename.isPending}>
          Save
        </Button>
        <Button size="sm" type="button" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </form>
    </Panel>
  );
}

/** The account's floor (#466): the minimum balance the nightly forecast scan
 * checks, emitting `forecast.shortfall` when the next 30 days project below
 * it. Clear sends an explicit null, which ends the warnings. */
function FloorEditor({
  account,
  onSaved,
  onCancel,
  onError,
}: {
  account: AccountOut;
  onSaved: () => void;
  onCancel: () => void;
  onError: (message: string) => void;
}) {
  const current = account.min_balance;
  const [value, setValue] = useState(current != null ? moneyEditText(current) : "");
  const save = useMutation({
    mutationFn: async (min_balance: string | null) => {
      const { error: err } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: account.id } },
        body: { min_balance },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onSaved,
    onError: (e) => onError(e.message),
  });

  const trimmed = value.trim();
  const valid = FLOOR_PATTERN.test(trimmed);
  return (
    <Panel title="Minimum balance">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Input
          aria-label="Minimum balance"
          className="w-32"
          inputMode="decimal"
          autoFocus
          placeholder="500.00"
          value={value}
          onChange={(e) => setValue(e.target.value)}
        />
        <Button size="sm" disabled={!valid || save.isPending} onClick={() => save.mutate(trimmed)}>
          Save
        </Button>
        {current != null && (
          <Button size="sm" variant="outline" disabled={save.isPending} onClick={() => save.mutate(null)}>
            Clear
          </Button>
        )}
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Purser warns (forecast.shortfall) when the next 30 days project below this.
        {account.type === "credit_card" && " A card is negative when owed: -4500.00 warns past 4,500 owed."}
        {trimmed !== "" && !valid && " Enter an amount such as 500.00."}
      </p>
    </Panel>
  );
}

/** A credit card's statement closing day (#674, decision 136): payments to
 * the card whose schedule sizes them from the statement cycle are resized
 * from it. Shows the day the card's history suggests; never applies it. */
function CloseDayEditor({
  account,
  onSaved,
  onCancel,
  onError,
}: {
  account: AccountOut;
  onSaved: () => void;
  onCancel: () => void;
  onError: (message: string) => void;
}) {
  const current = account.statement_close_day ?? null;
  const [value, setValue] = useState(current != null ? String(current) : "");
  const cycle = useQuery({
    queryKey: ["statement-cycle", account.id],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/accounts/{account_id}/statement-cycle", {
        params: { path: { account_id: account.id } },
      });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
  });
  const save = useMutation({
    mutationFn: async (statement_close_day: number | null) => {
      const { error: err } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: account.id } },
        body: { statement_close_day },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onSaved,
    onError: (e) => onError(e.message),
  });

  const day = Number(value.trim());
  const valid = /^\d{1,2}$/.test(value.trim()) && day >= 1 && day <= 31;
  const suggested = cycle.data?.suggested_close_day ?? null;
  return (
    <Panel title="Statement closing day">
      <p className="text-sm text-muted-foreground">
        {current != null ? `The statement closes on day ${current}.` : "No closing day set."}
      </p>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Input
          aria-label="Statement closing day"
          className="w-16"
          inputMode="numeric"
          autoFocus
          placeholder="15"
          value={value}
          onChange={(e) => setValue(e.target.value)}
        />
        <Button size="sm" disabled={!valid || save.isPending} onClick={() => save.mutate(day)}>
          Save
        </Button>
        {suggested != null && suggested !== current && (
          <Button size="sm" variant="outline" disabled={save.isPending} onClick={() => setValue(String(suggested))}>
            Use suggested day {suggested}
          </Button>
        )}
        {current != null && (
          <Button size="sm" variant="outline" disabled={save.isPending} onClick={() => save.mutate(null)}>
            Clear
          </Button>
        )}
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        The day of the month the statement closes (a later day than the month has means its last day). Card
        payments set to the statement cycle pay what the statement showed.
        {cycle.data && ` Suggestion: ${cycle.data.suggestion_detail}.`}
        {value.trim() !== "" && !valid && " Enter a day from 1 to 31."}
      </p>
    </Panel>
  );
}

/** The close panel: shows the live balance and, when nonzero, a leaf
 * category picker (defaulting to expenses.adjustments, which the server
 * auto-creates) for the final balancing transaction. */
function CloseAccountPanel({
  account,
  onDone,
  onCancel,
  onError,
}: {
  account: AccountOut;
  onDone: () => void;
  onCancel: () => void;
  onError: (message: string) => void;
}) {
  const [category, setCategory] = useState("expenses.adjustments");
  // The balancing adjustment zeroes POSTINGS — a brokerage headline adds
  // holdings, so use the postings figure when present.
  const postingsBalance = account.postings_balance ?? account.balance ?? "0";
  // A hand-valued asset or a loan closes with its leftover as a change in
  // value, never a category (#569, decision 190); for an asset "Sell or
  // dispose…" sets the date.
  const isAsset = account.type === "property" || account.type === "loan";
  const needsAdjustment = moneySign(postingsBalance) !== 0 && !isAsset;

  const categories = useQuery({ ...categoriesQuery, enabled: needsAdjustment });
  // Only leaf categories can carry postings (a path that is nobody's prefix).
  const leafPaths = useMemo(() => {
    const paths = (categories.data ?? []).map((c) => c.path);
    return paths.filter((p) => !paths.some((o) => o !== p && o.startsWith(`${p}.`)));
  }, [categories.data]);
  const categoryName = useMemo(() => namesFrom([categories.data]), [categories.data]);

  const close = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/accounts/{account_id}/close", {
        params: { path: { account_id: account.id } },
        body: needsAdjustment ? { adjustment_category: category } : {},
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => onError(e.message),
  });

  return (
    <Panel title={`Close ${account.name}`}>
      <p className="text-sm text-muted-foreground">
        Live balance: <span>{formatMoney(postingsBalance, { currency: account.currency })}</span>
      </p>
      {isAsset && moneySign(postingsBalance) !== 0 && (
        <p className="text-sm text-muted-foreground">
          {account.type === "loan"
            ? "Closing today posts this as a change in its balance, so the loan closes at zero."
            : "Closing today posts this as a change in value, so the asset closes at zero. To close " +
              "on a sale date, use Sell or dispose… instead."}
        </p>
      )}
      {needsAdjustment && (
        <div className="space-y-2">
          <label className="flex flex-col gap-1 text-sm font-medium">
            Balancing category
            <select className={selectClass} value={category} onChange={(e) => setCategory(e.target.value)}>
              {!leafPaths.includes("expenses.adjustments") && (
                <option value="expenses.adjustments">Adjustments (will be created)</option>
              )}
              {leafPaths.map((p) => (
                <option key={p} value={p}>
                  {categoryName(p)}
                </option>
              ))}
            </select>
          </label>
          <QueryState query={categories} what="categories" />
          <p className="text-sm text-muted-foreground">
            Purser will post a final balancing transaction of{" "}
            <span>{formatMoney(negateMoney(postingsBalance), { currency: account.currency })}</span> to this
            category.
          </p>
        </div>
      )}
      <div className="flex gap-2">
        <Button size="sm" variant="destructive" disabled={close.isPending} onClick={() => close.mutate()}>
          Confirm close
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </Panel>
  );
}
