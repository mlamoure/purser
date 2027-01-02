import { Pickable } from "../../agent-ui/Pickable";
import { AgentLiveTag, PreviousValue } from "../../agent-ui/LiveRow";
import { useLiveHighlight } from "../../agent-ui/useLiveHighlight";
/* The register's header (#124, restyled in #824): a breadcrumb, the type's
 * icon (which names the type on hover, #1489), the name and its favorite star
 * (#1580, decision 428), then labelled fields saying what is set (#1489,
 * decision 415; #1186, decision 229):
 * Synced through and Last synced, or Entered by hand for an account no feed
 * fills, a brokerage account's Holdings from, a minimum balance, a card's
 * statement closing day; with "Sync now" beside them and the sync's result
 * line under them (#1203), the balance with how it is computed, and
 * "Account options": rename, the account type (checking, savings and cash),
 * the minimum balance, a card's statement closing day, a brokerage account's
 * holdings source and its switches, the bank feed's sign setting, reconcile
 * (#1612), hide or unhide, close or reopen. Each option opens its editor in a
 * panel under the header; Reconcile opens a dialog. */

import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, Star } from "lucide-react";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { FLOOR_TYPES, invalidateBalanceChart } from "../../lib/accountChart";
import { providerName } from "../../lib/feedProviders";
import {
  INVESTMENT_GROUP_LABELS,
  INVESTMENT_KIND_LABELS,
  LOT_METHOD_LABELS,
  TAX_TREATMENT_LABELS,
  accountTypeLabel,
  investmentKindLabel,
  taxTreatmentLabel,
} from "../../lib/labels";
import type { TermsOut } from "../../lib/loanTypes";
import { formatMoney, moneyEditText, moneySign, negateMoney } from "../../lib/money";
import { categoriesQuery, namesFrom } from "../../lib/names";
import { useDocumentTitle } from "../../lib/useDocumentTitle";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { cn } from "../../lib/utils";
import { Field, Fields, LastSynced } from "../AccountFields";
import { TypeIcon } from "../AccountIcon";
import { LoanTermsForm } from "../loans/LoanTermsForm";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "../Menu";
import { QueryState } from "../QueryState";
import { SyncNowButton, SyncResult, connectionScope, connectionsQuery, isLive, useSyncNow } from "../SyncNow";
import { Hint } from "../Tooltip";
import { Badge, Button, Card, ErrorText, Input } from "../ui";
import { BankFeedSettings } from "./BankFeedSettings";
import { RECONCILE_TYPES, ReconcileDialog } from "./ReconcileDialog";
import { TransferSettings } from "./TransferSettings";

type AccountOut = components["schemas"]["AccountOut"];

const selectClass = "h-9 rounded-md border border-border bg-card px-2 text-sm";

// A decimal string with at most 4 places (NUMERIC(20,4)); the server checks too.
const THRESHOLD_PATTERN = /^-?\d{1,16}(\.\d{1,4})?$/;

type Editor = "general" | "rename" | "type" | "loan-terms" | "threshold" | "close-day" | "investment" | "holdings" | "feed" | "transfers" | "close" | null;

/** The types an account can be changed among (mirrors the server's
 * CHANGEABLE_TYPES, decision 415): they behave alike. */
const CHANGEABLE_TYPES = ["checking", "savings", "cash"] as const;

/** The connection that fills the account, once GET /connections answers;
 * null for a manual account. Read only for an account a connection fills. */
function useFeedConnection(account: AccountOut | undefined) {
  const connectionId = account?.connection_id ?? null;
  const connections = useQuery({ ...connectionsQuery, enabled: !!connectionId });
  if (!connectionId) return null;
  return connections.data?.find((c) => c.id === connectionId) ?? null;
}

/** Beside the account's name: makes it a favorite, or stops (#1580). As tall
 * as the name's line, so the header keeps its height. */
function FavoriteButton({ favorite, onChange }: { favorite: boolean; onChange: (favorite: boolean) => void }) {
  const name = favorite ? "Remove from favorites" : "Add to favorites";
  return (
    <Hint text={name} announced>
      <button
        type="button"
        aria-label={name}
        aria-pressed={favorite}
        onClick={() => onChange(!favorite)}
        className={cn(
          "flex h-8 w-8 shrink-0 items-center justify-center rounded-md hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
          favorite ? "text-primary" : "text-muted-foreground hover:text-foreground",
        )}
      >
        <Star aria-hidden="true" focusable="false" fill={favorite ? "currentColor" : "none"} className="h-5 w-5" />
      </button>
    </Hint>
  );
}

export function AccountHeader({
  account,
  balanceSummary = false,
  loanTerms,
}: {
  account: AccountOut | undefined;
  balanceSummary?: boolean;
  loanTerms?: {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    data: TermsOut | null | undefined;
    error: Error | null;
    retry: () => void;
  };
}) {
  const qc = useQueryClient();
  const isAdmin = useIsAdmin();
  useDocumentTitle(account?.name ?? "Account");
  const [localEditor, setLocalEditor] = useState<Exclude<Editor, "loan-terms">>(null);
  const editor = loanTerms?.open ? "loan-terms" : localEditor;
  const setEditor = (next: Editor) => {
    if (loanTerms?.open || next === "loan-terms") loanTerms?.onOpenChange(next === "loan-terms");
    setLocalEditor(next === "loan-terms" ? null : next);
  };
  // The panels' switches say what they do as help text under them (#1114).
  const helpId = useId();
  const [error, setError] = useState<string | null>(null);
  const [reconciling, setReconciling] = useState(false);
  // What the last reconcile did, until another option is chosen.
  const [reconciled, setReconciled] = useState<string | null>(null);
  const connection = useFeedConnection(account);
  // Sync now (#1203): the account's connection, while the account is open
  // and the connection not removed. It syncs every account the connection
  // fills, which its hint says.
  const sync = useSyncNow(connection);
  // `?feed_settings=1` (a sign change's link, #638) opens the account's feed
  // settings and marks them.
  const [params] = useSearchParams();
  const feedSettingsAsked = params.get("feed_settings") === "1";
  const transferSettingsAsked = params.get("transfer_settings") === "1";
  const transferSettingsShown = !!account?.transfer_alert && !account.closed_at;
  const feedSettingsShown = !!account && !account.closed_at;
  useEffect(() => {
    if (feedSettingsAsked && feedSettingsShown) setLocalEditor("feed");
    else if (transferSettingsAsked && transferSettingsShown) setLocalEditor("transfers");
  }, [account?.id, feedSettingsAsked, feedSettingsShown, transferSettingsAsked, transferSettingsShown]);

  // Focus: a panel takes it when it opens (its first control), and "Account
  // options" gets it back when the panel closes. The menu traps focus while
  // it is open, so the panel takes it as the menu closes, in place of the
  // menu's own return to its button.
  const optionsButton = useRef<HTMLButtonElement>(null);
  const panels = useRef<HTMLElement>(null);
  const fields = {
    name: account?.name,
    closed: account?.closed_at ? "closed" : null,
    hidden: account?.hidden_at ? "hidden" : null,
    favorite: account?.favorite_at ? "favorite" : null,
    balance: account && !balanceSummary ? formatMoney(account.balance, { currency: account.currency }) : null,
  };
  const highlight = useLiveHighlight("account", account?.id, fields, panels);
  const openingPanel = useRef(false);
  // The dialog opens once the menu has closed: the menu holds focus until then.
  const openingReconcile = useRef(false);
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
    // Investments shows an account's name, kind, group and tax type.
    qc.invalidateQueries({ queryKey: ["holdings-portfolio"] });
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
    setReconciled(null);
    openingPanel.current = true;
    setEditor(next);
  };

  const brokerage = account.type === "brokerage";
  // The provider that fills the account, by name; null for a manual account.
  const provider = account.feed_provider ? providerName(account.feed_provider) : null;
  // A brokerage account's holdings have their own source: the same feed, or
  // entered in Purser.
  const holdingsFrom = !brokerage ? null : account.holdings_source === "manual" ? "entered in Purser" : provider;
  const typeChangeable = (CHANGEABLE_TYPES as readonly string[]).includes(account.type);

  // The holdings switch names the feed: the account's provider, SimpleFIN
  // when it has none yet.
  const feedName = provider ?? providerName("simplefin");
  const holdingsOptions = brokerage && !closed && (isAdmin || account.holdings_source === "feed");
  const syncable = !!connection && isLive(connection) && !closed;

  return (
    <header ref={panels} {...highlight?.props} className="space-y-2.5">
      <nav aria-label="Breadcrumb" className="flex gap-1.5 text-[13px] text-muted-foreground">
        <Link to="/accounts" className="hover:text-foreground hover:underline">
          Accounts
        </Link>
        <span aria-hidden="true">›</span>
        <span aria-current="page">{account.name}</span>
      </nav>
      <div className="flex flex-wrap items-end justify-between gap-x-6 gap-y-3">
        <div className="min-w-0 flex-1 basis-72 space-y-1">
          <div className="flex items-start gap-1">
          <Pickable anchor={{ kind: "account", account_id: account.id }} label={`Account · ${account.name}`}>
          <h1 className="flex min-w-0 flex-wrap items-center gap-2 text-2xl font-semibold tracking-tight">
            <span className="flex text-muted-foreground">
              <TypeIcon type={account.type} kind={account.asset?.kind} className="h-5 w-5" />
            </span>
            {account.name}
            {highlight?.agent && <AgentLiveTag />}
            {hidden && <Badge>hidden</Badge>}
            {closed && <Badge variant="amber">closed</Badge>}
          </h1>
          </Pickable>
          <FavoriteButton favorite={!!account.favorite_at} onChange={(favorite) => patch.mutate({ favorite })} />
          </div>
          {brokerage && (
            <p className="flex flex-wrap gap-1.5">
              <Badge>{investmentKindLabel(account.investment_kind)}</Badge>
              <Badge>{taxTreatmentLabel(account.tax_treatment)}</Badge>
            </p>
          )}
          <PreviousValue previous={highlight?.previous("name")} current={fields.name} />
          <PreviousValue previous={highlight?.previous("hidden")} current={fields.hidden} />
          <PreviousValue previous={highlight?.previous("closed")} current={fields.closed} />
          <div className="flex flex-wrap items-end gap-x-7 gap-y-2 pt-1">
            <Fields>
              {/* Where the transactions come from (#1186): the feed's
                  provider and when it last synced, or nobody. */}
              {provider ? (
                <>
                  <Field label="Synced through">{provider}</Field>
                  {connection && (
                    <Field label="Last synced">
                      <LastSynced at={connection.last_fetch_at} />
                    </Field>
                  )}
                </>
              ) : (
                <Field label="Transactions">Entered by hand</Field>
              )}
              {holdingsFrom && <Field label="Holdings from">{holdingsFrom}</Field>}
              {FLOOR_TYPES.has(account.type) && account.min_balance != null && (
                <Field label="Minimum balance">
                  {formatMoney(account.min_balance, { currency: account.currency })}
                </Field>
              )}
              {account.type === "credit_card" && account.statement_close_day != null && (
                <Field label="Statement closes">Day {account.statement_close_day}</Field>
              )}
            </Fields>
            {syncable && (
              <SyncNowButton
                sync={sync}
                connections={[connection]}
                hint={connectionScope(connection, { includeProvider: false })}
              />
            )}
          </div>
          {syncable && <SyncResult sync={sync} accountId={account.id} />}
        </div>
        <div className="flex items-end gap-5">
          {!balanceSummary && (
            <Pickable
              anchor={{ kind: "account", account_id: account.id, field: "balance" }}
              label={`Account balance · ${account.name} · ${formatMoney(account.balance, { currency: account.currency })}`}
            >
            <div className="text-right">
            <p className="text-xs text-muted-foreground">Balance</p>
            <p className="text-[1.75rem] font-semibold leading-tight tracking-tight">
              {fields.balance}
            </p>
            <PreviousValue previous={highlight?.previous("balance")} current={fields.balance} />
            {account.balance_method === "postings+holdings" && (
              <p className="text-xs text-muted-foreground">
                cash {formatMoney(account.postings_balance, { currency: account.currency })} + holdings
                {account.balance_as_of ? ` as of ${formatDate(account.balance_as_of)}` : ""}
              </p>
            )}
            </div>
            </Pickable>
          )}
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
                if (openingReconcile.current) setReconciling(true);
                openingReconcile.current = false;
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
                  <MenuItem onSelect={() => choose("general")}>Account settings…</MenuItem>
                  <MenuSeparator />
                  <MenuItem onSelect={() => choose("rename")}>Rename…</MenuItem>
                  {typeChangeable && <MenuItem onSelect={() => choose("type")}>Account type…</MenuItem>}
                  {loanTerms && <MenuItem onSelect={() => choose("loan-terms")}>Loan terms…</MenuItem>}
                  {FLOOR_TYPES.has(account.type) && (
                    <MenuItem onSelect={() => choose("threshold")}>
                      {account.min_balance != null ? "Change minimum balance…" : "Set minimum balance…"}
                    </MenuItem>
                  )}
                  {account.type === "credit_card" && (
                    <>
                      <MenuItem onSelect={() => choose("threshold")}>
                        {account.credit_limit != null ? "Change credit limit…" : "Set credit limit…"}
                      </MenuItem>
                      <MenuItem onSelect={() => choose("close-day")}>Statement closing day…</MenuItem>
                    </>
                  )}
                  {brokerage && <MenuItem onSelect={() => choose("investment")}>Kind and tax type…</MenuItem>}
                  {holdingsOptions && <MenuItem onSelect={() => choose("holdings")}>Holdings…</MenuItem>}
                  {transferSettingsShown && <MenuItem onSelect={() => choose("transfers")}>Transfer settings…</MenuItem>}
                  {feedSettingsShown && <MenuItem onSelect={() => choose("feed")}>Bank feed settings…</MenuItem>}
                  {RECONCILE_TYPES.has(account.type) && (
                    <MenuItem
                      onSelect={() => {
                        choose(null);
                        openingReconcile.current = true;
                      }}
                    >
                      Reconcile…
                    </MenuItem>
                  )}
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
      {editor === "type" && typeChangeable && !closed && (
        <TypePanel account={account} onDone={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {editor === "loan-terms" && loanTerms && !closed && (
        <Panel title="Loan terms" onClose={() => setEditor(null)} focusFirst={loanTerms.data !== undefined}>
          {loanTerms.data !== undefined ? (
            <LoanTermsForm key={account.id} terms={loanTerms.data} accountId={account.id} currency={account.currency} onClose={() => setEditor(null)} />
          ) : loanTerms.error ? (
            <>
              <ErrorText>{loanTerms.error.message}</ErrorText>
              <Button type="button" size="sm" variant="outline" onClick={loanTerms.retry}>Retry</Button>
            </>
          ) : <p role="status" className="text-sm text-muted-foreground">Loading loan terms…</p>}
        </Panel>
      )}
      {(editor === "general" || editor === "transfers" || editor === "feed") && !closed && (
        <Panel title="Account settings" onClose={() => setEditor(null)} focusFirst={feedSettingsAsked || transferSettingsAsked}>
          <nav aria-label="Account settings sections" className="flex flex-wrap gap-2 border-b border-border pb-2">
            <Button type="button" size="sm" variant={editor === "general" ? "outline" : "ghost"}
              data-settings-section aria-pressed={editor === "general"} onClick={() => setEditor("general")}>General</Button>
            {transferSettingsShown && (
              <Button type="button" size="sm" variant={editor === "transfers" ? "outline" : "ghost"}
                data-settings-section aria-pressed={editor === "transfers"} onClick={() => setEditor("transfers")}>Transfers</Button>
            )}
            <Button type="button" size="sm" variant={editor === "feed" ? "outline" : "ghost"}
              data-settings-section aria-pressed={editor === "feed"} onClick={() => setEditor("feed")}>Bank feed</Button>
          </nav>
          {editor === "general" && (
            <section aria-label="General" className="flex flex-wrap gap-2">
              <Button size="sm" variant="outline" onClick={() => setEditor("rename")}>Rename…</Button>
              {typeChangeable && <Button size="sm" variant="outline" onClick={() => setEditor("type")}>Account type…</Button>}
              {loanTerms && <Button size="sm" variant="outline" onClick={() => setEditor("loan-terms")}>Loan terms…</Button>}
              {FLOOR_TYPES.has(account.type) && (
                <Button size="sm" variant="outline" onClick={() => setEditor("threshold")}>Minimum balance…</Button>
              )}
              {account.type === "credit_card" && (
                <>
                  <Button size="sm" variant="outline" onClick={() => setEditor("threshold")}>Credit limit…</Button>
                  <Button size="sm" variant="outline" onClick={() => setEditor("close-day")}>Statement closing day…</Button>
                </>
              )}
              {brokerage && <Button size="sm" variant="outline" onClick={() => setEditor("investment")}>Kind and tax type…</Button>}
              {holdingsOptions && <Button size="sm" variant="outline" onClick={() => setEditor("holdings")}>Holdings…</Button>}
            </section>
          )}
          {editor === "transfers" && account.transfer_alert && (
            <TransferSettings accountId={account.id} setting={account.transfer_alert} onClose={() => setEditor(null)} />
          )}
          {editor === "feed" && <BankFeedSettings key={account.id} account={account} />}
        </Panel>
      )}
      {editor === "threshold" && !closed && (
        <ThresholdEditor account={account} onSaved={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {editor === "close-day" && !closed && (
        <CloseDayEditor account={account} onSaved={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {editor === "investment" && brokerage && !closed && (
        <Panel title="Kind and tax type" onClose={() => setEditor(null)}>
          {/* The kind first: the server fills the group and tax type it
              implies (decision 336), and either may then be changed. */}
          <div className="flex flex-wrap gap-4">
            {(
              [
                ["investment_kind", "Kind", INVESTMENT_KIND_LABELS, account.investment_kind],
                ["investment_group", "Group", INVESTMENT_GROUP_LABELS, account.investment_group],
                ["tax_treatment", "Tax type", TAX_TREATMENT_LABELS, account.tax_treatment],
              ] as const
            ).map(([field, label, options, value]) => (
              <label key={field} className="flex items-center gap-2 text-sm text-muted-foreground">
                {label}
                <select
                  aria-label={label}
                  className={selectClass}
                  value={value ?? ""}
                  disabled={patch.isPending}
                  onChange={(e) => patch.mutate({ [field]: e.target.value } as components["schemas"]["AccountUpdate"])}
                >
                  {Object.entries(options).map(([key, text]) => (
                    <option key={key} value={key}>{text}</option>
                  ))}
                </select>
              </label>
            ))}
          </div>
          <p className="max-w-prose text-xs text-muted-foreground">
            The kind sets the group and tax type; change either for an account they do not fit (one outside
            the US, say). The group is the account&apos;s heading under Investments.
          </p>
          {/* Only where Purser records the sales (decision 370): on a feed
              account a sale is the broker's closed lot, which names its own. */}
          {account.holdings_source === "manual" && (
            <>
              <label className="flex items-center gap-2 text-sm text-muted-foreground">
                Lots sold first
                <select
                  aria-label="Lots sold first"
                  className={selectClass}
                  value={account.lot_method}
                  disabled={patch.isPending}
                  onChange={(e) => patch.mutate({ lot_method: e.target.value as AccountOut["lot_method"] })}
                >
                  {Object.entries(LOT_METHOD_LABELS).map(([key, text]) => (
                    <option key={key} value={key}>{text}</option>
                  ))}
                </select>
              </label>
              <p className="max-w-prose text-xs text-muted-foreground">
                A sale that names no lots takes these first when every share is in a lot. A sale with shares
                outside every lot, and a transfer out, still name their lots.
              </p>
            </>
          )}
        </Panel>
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
                a transaction, say), it posts one 'Balance adjustment (invested cash)' entry for the difference, which is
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
      {editor === "close" && !closed && (
        <CloseAccountPanel account={account} onDone={done} onCancel={() => setEditor(null)} onError={setError} />
      )}
      {reconciling && !closed && (
        <ReconcileDialog
          account={account}
          trigger={optionsButton.current}
          onClose={() => setReconciling(false)}
          onDone={(message) => {
            setReconciling(false);
            setReconciled(message);
          }}
        />
      )}
      {reconciled && (
        <p role="status" className="text-[13px] text-muted-foreground">
          {reconciled}
        </p>
      )}
      <ErrorText>{error}</ErrorText>
    </header>
  );
}

/** The first control in a panel's body (past its title and Done). */
function firstControl(within: HTMLElement | null): HTMLElement | null {
  const selected = within?.querySelector<HTMLElement>("[data-settings-section][aria-pressed=true]");
  if (selected) return selected;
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

/** The account type, among checking, savings and cash (#1489, decision 415):
 * they behave alike, so the change shows only in the account's icon and its
 * type's name. */
function TypePanel({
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
  const [type, setType] = useState(account.type);
  const helpId = useId();
  const save = useMutation({
    mutationFn: async (next: (typeof CHANGEABLE_TYPES)[number]) => {
      const { error: err } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: account.id } },
        body: { type: next },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => onError(e.message),
  });
  return (
    <Panel title="Account type">
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          if (type !== account.type) save.mutate(type as (typeof CHANGEABLE_TYPES)[number]);
          else onCancel();
        }}
      >
        <fieldset className="space-y-1.5" aria-describedby={helpId}>
          <legend className="sr-only">Account type</legend>
          {CHANGEABLE_TYPES.map((t) => (
            <label key={t} className="flex items-center gap-2 text-sm">
              <input type="radio" name="account-type" value={t} checked={type === t} onChange={() => setType(t)} />
              {accountTypeLabel(t)}
            </label>
          ))}
        </fieldset>
        <p id={helpId} className="max-w-prose text-xs text-muted-foreground">
          Checking, savings and cash accounts work the same way in Purser: the type changes the account&apos;s
          icon. Nothing in the register changes.
        </p>
        <div className="flex gap-2">
          <Button size="sm" type="submit" disabled={save.isPending}>
            Save
          </Button>
          <Button size="sm" type="button" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        </div>
      </form>
    </Panel>
  );
}

/** Optional threshold for the nightly forecast alert. */
function ThresholdEditor({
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
  const isCard = account.type === "credit_card";
  const field = isCard ? "credit_limit" : "min_balance";
  const label = isCard ? "Credit limit" : "Minimum balance";
  const example = isCard ? "10000.00" : "500.00";
  const current = account[field];
  const [value, setValue] = useState(current != null ? moneyEditText(current) : "");
  const save = useMutation({
    mutationFn: async (value: string | null) => {
      const { error: err } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: account.id } },
        body: { [field]: value },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onSaved,
    onError: (e) => onError(e.message),
  });

  const trimmed = value.trim();
  const valid = THRESHOLD_PATTERN.test(trimmed) && (!isCard || moneySign(trimmed) > 0);
  return (
    <Panel title={label}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Input
          aria-label={label}
          className="w-32"
          inputMode="decimal"
          autoFocus
          placeholder={example}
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
        {isCard
          ? "Purser warns when the next 30 days project an amount owed above this limit."
          : "Purser warns when the next 30 days project a balance below this minimum."}
        {trimmed !== "" && !valid && ` Enter ${isCard ? "a positive amount" : "an amount"} such as ${example}.`}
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
