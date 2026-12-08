/* One row of a register (#112, restyled in #824): date, payee (a transfer
 * reads "Transfer to X" / "Transfer from X", its payee or description under
 * it, #1186) with what is worth knowing about the row as tags under it, the
 * category cell with the
 * decisions the row is waiting for, the amount, the balance (or, in a list
 * across every account, the account), the row's History (#981) and a "more
 * actions" menu. Panels a row
 * opens (the split editor, voiding it, an override, accepting an adjustment,
 * editing a hand entry or a hand-made transfer, "Mark paid") open in a
 * full-width row under it.
 *
 * Shared by the account register and the Transactions page (#825) through
 * RegisterTable. */

import { Fragment, useEffect, useId, useRef, useState, type ButtonHTMLAttributes, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { MoreHorizontal } from "lucide-react";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { invalidateBalanceChart } from "../../lib/accountChart";
import { askAi, askResultText, type AskResult } from "../../lib/categorize";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneyEditText, moneySign } from "../../lib/money";
import { categoryValueLabel, transferLabel, usePathNames } from "../../lib/names";
import { isHandEntry } from "../../lib/registerViews";
import { splitCard, splitSummary } from "../../lib/splits";
import { transferSecondLine } from "../../lib/transfers";
import { cn, overrideBody } from "../../lib/utils";
import CategorySelect, { SECURITIES_TRADE_VALUE } from "../CategorySelect";
import { LinkRuleOptions, type LinkFlags } from "../LinkRule";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "../Menu";
import PaidPicker from "../PaidPicker";
import { SplitCardBody } from "../SplitCard";
import SplitEditor from "../SplitEditor";
import { DetailCard, Explainer, Hint } from "../Tooltip";
import { Badge, Button, ErrorText, Input, Td } from "../ui";
import { EditPosted, type EditReceipt } from "./EditPosted";
import { MergeRecordCell, SPLIT_ENTRY_STATES } from "./Merge";
import { RowHistoryButton } from "./RowHistory";
import { SplitCardPanel } from "./SplitCardPanel";
import { VoidForm, canVoid, voidReasonLabel } from "./VoidForm";

type TransactionOut = components["schemas"]["TransactionOut"];
type MatchOut = components["schemas"]["MatchOut"];
type TransferCandidateOut = components["schemas"]["TransferCandidateOut"];
type TransferPartnersOut = components["schemas"]["TransferPartnersOut"];

/** The table's columns: Date, Payee, Category, Amount, Balance or Account,
 * and the menu. Panels under a row span them all. */
export const REGISTER_COLUMNS = 6;

/** A quiet button for a decision in the category cell. */
function DecisionButton({
  primary = false,
  className,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { primary?: boolean }) {
  return (
    <Button
      size="sm"
      variant={primary ? "default" : "outline"}
      className={cn("h-7 px-2.5", className)}
      {...props}
    />
  );
}

/** A split transaction's cell (issues #274 and #590, decisions 87 and 118;
 * #1080): the row's main line and the count of its other lines ("Salary &
 * wages +6"), every line listed for screen readers; it opens the split
 * editor. Hovering or focusing it shows the split card (#1114, decision
 * 210). Seen from the register of an account one of its lines books to, the
 * row reads "Split from <account>": the split belongs to that other
 * account's row, and the card marks this account's line. */
export function SplitCell({
  t,
  accountPath,
  currency,
  open,
  onToggle,
}: {
  t: TransactionOut;
  accountPath: string;
  currency?: string | null;
  open: boolean;
  onToggle: () => void;
}) {
  const pathName = usePathNames();
  const elsewhere = !!t.split_account_path && t.split_account_path !== accountPath;
  const summary = splitSummary(t, pathName, currency);
  const card = splitCard(t, pathName, elsewhere ? accountPath : null);
  const button = (
    <Button size="sm" variant="outline" className="h-7 px-2.5" aria-expanded={open} onClick={onToggle}>
      {elsewhere ? `Split from ${pathName(t.split_account_path)}` : summary.label}
      {summary.lines && <span className="sr-only">. Split: {summary.lines}</span>}
    </Button>
  );
  const cell = card ? (
    <DetailCard
      card={
        elsewhere ? (
          <SplitCardBody
            card={card}
            currency={currency}
            title={`One line of a split on ${pathName(t.split_account_path)}`}
            sub={[t.payee || t.description, formatDate(t.date), `${card.count} lines`].filter(Boolean).join(" · ")}
            hint="Click to open the split"
          />
        ) : (
          <SplitCardBody card={card} currency={currency} hint="Click to edit the lines" />
        )
      }
    >
      {button}
    </DetailCard>
  ) : (
    // A row whose lines did not come with it ("Split (n)").
    <Hint text="A split row: one bank amount across categories and accounts. Open to edit its lines.">{button}</Hint>
  );
  // An account line whose bank row has not arrived a week after the split
  // (#627, decision 180): the line's leg is still Purser's own.
  // Seen from the destination, the row says its split entry's state instead
  // (a tag under the payee, #1042).
  if (!t.split_unbacked || t.split_entry) return cell;
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {cell}
      <ExplainedTag
        variant="amber"
        label="no matching row yet"
        why="An account line of this split is a split entry still waiting for its account's bank row."
        action="When the row arrives Purser matches it, or offers it in Needs attention; several entries for one row are merged in that account's register."
      />
    </span>
  );
}

/** The category cell of an asset value entry: what it is, and Undo for a
 * live one (the reversal pair; the original stays in the history). */
function ValueChangeCell({ t }: { t: TransactionOut }) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const undo = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/value-changes/{transaction_id}/reverse", {
        params: { path: { transaction_id: t.id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["transactions"] });
      qc.invalidateQueries({ queryKey: ["register"] });
      qc.invalidateQueries({ queryKey: ["accounts"] });
      qc.invalidateQueries({ queryKey: ["account"] });
      qc.invalidateQueries({ queryKey: ["networth"] });
      invalidateBalanceChart(qc);
    },
    onError: (e) => setError(e.message),
  });
  const live = t.status === "posted" && moneySign(t.amount) !== 0 && !t.has_linked_originals;
  return (
    <span className="flex flex-col">
      <span className="flex items-center gap-2 text-sm text-muted-foreground">
        {t.money_put_in ? (
          <Explainer
            focusable
            name="Money put in"
            body="Money put into this asset that no tracked account paid."
            action="To correct it, undo it and record the right figure."
          >
            <span>Money put in</span>
          </Explainer>
        ) : (
          <Explainer
            focusable
            name="Value change"
            body="A change in this asset's value."
            action="To correct it, undo it (an agent's reverse_value_change, or the REST API) and record the right figure."
          >
            <span>Value change</span>
          </Explainer>
        )}
        {live && (
          <button
            type="button"
            className="text-xs font-medium text-primary hover:underline disabled:opacity-50"
            disabled={undo.isPending}
            aria-label={`Undo the ${formatDate(t.date)} ${t.money_put_in ? "money put in" : "value change"}`}
            onClick={() => {
              if (window.confirm("Undo this entry? Purser records a reversal; the original stays in the history."))
                undo.mutate();
            }}
          >
            Undo
          </button>
        )}
      </span>
      {error && <span className="text-xs text-destructive">{error}</span>}
    </span>
  );
}

/** The PATCH body for a category cell value: "Securities trade" is sent as
 * `securities_trade: true` (#591, decision 119), anything else as a category
 * (with the register account, the side a transfer keeps). */
export function categoryBody(
  value: string,
  accountPath: string,
): { securities_trade: true } | { category: string; account: string } {
  return value === SECURITIES_TRADE_VALUE
    ? { securities_trade: true }
    : { category: value, account: accountPath };
}

export { isHandEntry };

/** A quiet tag whose meaning is its tooltip (an Explainer: `name`, which
 * defaults to the label, `why` and the optional `action`; a Hint with
 * `hint`) and, for a screen reader, part of its name (as "Needs review"
 * carries its reason). Tab reaches it, so a keyboard opens the tooltip. */
function ExplainedTag({
  label,
  why,
  name,
  action,
  hint = false,
  variant,
  className,
}: {
  label: string;
  why: string;
  name?: string;
  action?: string;
  hint?: boolean;
  variant?: "amber";
  className?: string;
}) {
  const badge = (
    <Badge variant={variant} className={className}>
      {label}
      <span className="sr-only">: {action ? `${why} ${action}` : why}</span>
    </Badge>
  );
  if (hint)
    return (
      <Hint focusable announced text={why}>
        {badge}
      </Hint>
    );
  return (
    <Explainer
      focusable
      announced
      name={name ?? label.charAt(0).toUpperCase() + label.slice(1)}
      body={why}
      action={action}
    >
      {badge}
    </Explainer>
  );
}

/** Splits (#590): a bank pending is split once it posts (the posted row
 * replaces it); transfers, trade cash and asset value entries never split. */
export function canSplit(t: TransactionOut): boolean {
  return (
    t.split_lines === 0 &&
    !t.merge &&
    !t.is_transfer &&
    !t.securities_trade &&
    !t.value_change &&
    !t.starting_balance &&
    moneySign(t.amount) !== 0 &&
    !t.void &&
    (t.status === "posted" || (t.status === "pending" && t.origin !== "import"))
  );
}

const REVIEW_REASONS: Record<
  NonNullable<TransactionOut["review_reason"]>,
  { label: string; what: string; action: string }
> = {
  uncategorized: {
    label: "no category",
    what: "A bank-sync row with no category.",
    action: "Give it one and it no longer needs review.",
  },
  reconciliation_adjustment: {
    label: "reconciliation adjustment",
    what: "The difference a reconcile posted.",
    action: "Change its category or split it to explain it, or accept it as it is.",
  },
};

/** "Needs review", its reason the tooltip (decision 141, an Explainer) and,
 * for a screen reader, part of its name. */
export function ReviewTag({ reason }: { reason?: TransactionOut["review_reason"] }) {
  const why = reason ? REVIEW_REASONS[reason] : null;
  if (!why) return <Badge variant="amber">Needs review</Badge>;
  return (
    <Explainer focusable announced name={`Needs review: ${why.label}`} body={why.what} action={why.action}>
      <Badge variant="amber">
        Needs review
        <span className="sr-only">
          : {why.label}. {why.what} {why.action}
        </span>
      </Badge>
    </Explainer>
  );
}

/** Where a category came from (the audit trail's provenance), as a quiet
 * tag with an Explainer: `name` its title, `why` what it means, `action`
 * where to look further. */
// A manual entry's category and one chosen on the pending row read alike,
// "manual" (#981): a person or an API token chose it either way, and the
// row's history says who and when.
const MANUAL_CATEGORY = {
  label: "manual",
  name: "Manual category",
  why: "A person or an API token chose this category: on a manual entry this row settled, or on the pending row before it posted.",
};
const PROVENANCE: Record<string, { label: string; name: string; why: string; action?: string }> = {
  rule: { label: "by a rule", name: "Category from a rule", why: "A categorization rule set this category." },
  ai: { label: "by AI", name: "Category chosen by AI", why: "The AI model you set up chose this category." },
  deterministic: {
    label: "automatic",
    name: "Automatic category",
    why: "Purser set this category from the payee's history or the bank's own category.",
  },
  hand_entry: MANUAL_CATEGORY,
  person: MANUAL_CATEGORY,
  schedule: {
    label: "schedule",
    name: "Category from a schedule",
    why: "This row settled a scheduled transaction and took the schedule's category.",
    action: "The row's history names the schedule.",
  },
};

export type RegisterRowProps = {
  t: TransactionOut;
  /** The account the row is seen from: the register's, or the row's own in
   * a list across every account. */
  accountPath: string;
  /** The register account's currency (USD when unknown). */
  currency?: string | null;
  candidates: TransferCandidateOut[];
  proposed: MatchOut[];
  /** The register is a brokerage account whose holdings come from the feed:
   * its category picker offers "Securities trade" (#591, decision 119). */
  brokerageFeed?: boolean;
  /** The account the row is seen from has no bank feed (Cash): no bank row
   * will come to pay an expected row, so Mark paid posts it as entered
   * (#1186). */
  noFeed?: boolean;
  /** Open the row's edit form when it is first shown (a link's `&edit=1`,
   * #1188): only on a row that offers it, a hand entry or a hand-made
   * transfer no bank row backs. */
  startEditing?: boolean;
  /** This row is the replacement of a posted row recategorized in this
   * session; the value is the category cell it had before (#541). */
  correctedFrom?: string;
  /** A posted row was corrected: `id` is the replacement row the register
   * now shows, `previous` the category cell value it replaced. */
  onEditApplied?: (receipt: EditReceipt) => void;
  onCorrected?: (id: string, previous: string) => void;
  /** The correction on this row was undone. */
  onUndone?: (id: string) => void;
  /** An AI provider is configured, so the row can be sent to the AI for
   * categorization (#776, #1046). */
  aiConfigured?: boolean;
  /** What the AI answered about this row, when the register asked. */
  aiResult?: AskResult;
  /** The AI answered: `id` is the row that carries the answer now (a posted
   * row that changed is replaced, so its answer belongs to the replacement). */
  onAiResult?: (id: string, result: AskResult) => void;
  /** The fifth column: the running balance (the register), or the row's
   * account (a list across every account, #825). */
  fifth?: ReactNode;
};

type Panel = "split" | "split-card" | "void" | "override" | "paid" | "accept" | "edit" | "partners" | "link" | "posted-edit" | null;

export function RegisterRow({
  t,
  accountPath,
  brokerageFeed = false,
  noFeed = false,
  startEditing = false,
  currency,
  candidates,
  proposed,
  correctedFrom,
  onCorrected,
  onEditApplied,
  onUndone,
  aiConfigured = false,
  aiResult,
  onAiResult,
  fifth,
}: RegisterRowProps) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const refresh = () => qc.invalidateQueries();
  const pathName = usePathNames();
  const [editCategory, setEditCategory] = useState<string>();
  const [panel, setPanel] = useState<Panel>(null);
  const open = (next: Panel) => {
    setError(null);
    setPanel(next);
  };
  const close = () => {
    setError(null);
    setPanel(null);
    setEditCategory(undefined);
  };
  // A panel that closes hands focus back to the row's "More actions" button
  // (it would otherwise drop to the page with the panel's buttons).
  const moreButton = useRef<HTMLButtonElement>(null);
  const hadPanel = useRef(false);
  useEffect(() => {
    if (panel) hadPanel.current = true;
    else if (hadPanel.current) {
      hadPanel.current = false;
      moreButton.current?.focus();
    }
  }, [panel]);

  const credit = moneySign(t.amount) > 0;
  const direction = credit ? "credit" : "debit";
  const name = t.payee || t.description || `the ${formatDate(t.date)} transaction`;
  const candidate = candidates.find((c) => c.outgoing_id === t.id || c.incoming_id === t.id);
  const match = proposed.find((m) => m.posted_id === t.id);
  const handEntry = isHandEntry(t);
  // Schedule-instance actions (#236): an `expected` row a schedule
  // materialized can be overridden (pins it), skipped (the slot stays
  // filled, it never comes back) or marked paid against a posted row.
  const isInstance = t.status === "expected" && !!t.schedule_id;
  const unscheduled = t.status === "expected" && !t.schedule_id;

  const categoryValue = t.is_transfer
    ? `[${t.transfer_account_path ?? ""}]`
    : t.securities_trade
      ? SECURITIES_TRADE_VALUE
      : (t.category_path ?? "");
  const uncategorized = categoryValue === "" || /(^|\.)uncategorized$/.test(categoryValue);

  // A posted row is immutable (DESIGN §4): recategorizing it records a
  // reversal and a corrected replacement. That is the normal way to fix a
  // category, so it asks nothing first (#541); the replacement row then
  // offers "Changed from X · Undo".
  const [ruleProposed, setRuleProposed] = useState(false);
  const recategorize = useMutation({
    mutationFn: async (category: string) => {
      const { data, error: err } = await api.PATCH("/transactions/{tx_id}", {
        params: { path: { tx_id: t.id } },
        body: categoryBody(category, accountPath),
      });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: (data) => {
      setError(null);
      setRuleProposed(!!data?.suggestion_id);
      if (t.status === "posted" && data?.id) onCorrected?.(data.id, categoryValue);
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  // "Transfer to X" past the window (#798, decision 195): the server merges
  // with X's row only within the household's transfer window. When X has no
  // such row but has exactly opposite rows farther away, the person picks one
  // (linked by an explicit confirm, whatever the dates) or none.
  const [partners, setPartners] = useState<(TransferPartnersOut & { target: string }) | null>(null);
  const linkable =
    (t.status === "posted" || t.status === "pending") && !t.is_transfer && t.split_lines === 0;
  const chooseCategory = useMutation({
    mutationFn: async (next: string) => {
      if (t.status === "posted" && t.has_linked_originals && t.is_transfer && next !== categoryValue) {
        setEditCategory(next);
        open("posted-edit");
        return;
      }
      const target = /^\[(.+)\]$/.exec(next)?.[1];
      if (target && linkable) {
        // A row the server cannot link by hand (not a bank row, say) answers
        // with an error: the conversion then goes ahead as before.
        const { data } = await api.GET("/matching/transfer-partners", {
          params: { query: { transaction_id: t.id, account: target } },
        });
        // Any exactly opposite row there: the person picks it, with the
        // link's options (decision 241), or none.
        if (data && data.rows.length > 0) {
          setPartners({ ...data, target });
          open("partners");
          return;
        }
      }
      recategorize.mutate(next);
    },
    onError: (e) => setError(e.message),
  });
  const linkPartner = useMutation({
    mutationFn: async ({ otherId, flags }: { otherId: string; flags: LinkFlags }) => {
      const pair = credit
        ? { outgoing_id: otherId, incoming_id: t.id }
        : { outgoing_id: t.id, incoming_id: otherId };
      const { data, error: err } = await api.POST("/matching/confirm-transfer", {
        body: { ...pair, ...flags },
      });
      if (err) throw new Error(errorDetail(err));
      return (data as { rule_id?: string } | undefined)?.rule_id;
    },
    onSuccess: () => {
      close();
      setPartners(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });

  // Undo puts the previous category back the only way a posted row allows:
  // one more correction (reversal + replacement), through the same PATCH.
  // The ledger keeps both corrections; the register shows the row as it was.
  const undoCorrection = useMutation({
    mutationFn: async (previous: string) => {
      const { error: err } = await api.PATCH("/transactions/{tx_id}", {
        params: { path: { tx_id: t.id } },
        body: categoryBody(previous, accountPath),
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      onUndone?.(t.id);
      refresh();
    },
    onError: (e) => setError(e.message),
  });

  const useAction = (fn: () => Promise<{ error?: unknown }>) =>
    useMutation({
      mutationFn: async () => {
        const { error: err } = await fn();
        if (err) throw new Error(errorDetail(err));
      },
      onSuccess: refresh,
      onError: (e: Error) => setError(e.message),
    });

  const confirmMatch = useAction(() =>
    api.POST("/matching/{match_id}/confirm", { params: { path: { match_id: match?.id ?? "" } } }),
  );
  const rejectMatch = useAction(() =>
    api.POST("/matching/{match_id}/reject", { params: { path: { match_id: match?.id ?? "" } } }),
  );
  const unlink = useAction(() =>
    api.POST("/transactions/{tx_id}/unlink-transfer", { params: { path: { tx_id: t.id } } }),
  );
  const postTx = useAction(() =>
    api.POST("/transactions/{tx_id}/post", { params: { path: { tx_id: t.id } } }),
  );
  // Mark paid on an account with no bank feed (#1186): there is no bank row
  // to match, so the expected row posts as entered.
  const paidAsEntered = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/transactions/{tx_id}/post", { params: { path: { tx_id: t.id } } });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setPanel(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  // Skip a schedule instance; delete a hand entry.
  const voidTx = useAction(() =>
    api.POST("/transactions/{tx_id}/void", { params: { path: { tx_id: t.id } } }),
  );
  // A voided row (#637): the zero row a posted void left, or a voided pending
  // (a void row). Restore undoes it.
  const voided = !!t.void;
  const restoreTx = useAction(() =>
    api.POST("/transactions/{tx_id}/restore", { params: { path: { tx_id: t.id } } }),
  );

  const confirmTransfer = useMutation({
    mutationFn: async (pair: { outgoing_id: string; incoming_id: string } & LinkFlags) => {
      const { data, error: err } = await api.POST("/matching/confirm-transfer", { body: pair });
      if (err) throw new Error(errorDetail(err));
      return (data as { rule_id?: string } | undefined)?.rule_id;
    },
    onSuccess: () => {
      close();
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  // "Not a transfer" (#386): a pair with an inbox card is rejected through
  // the card, so the inbox and the register agree; an older pair, which has
  // no card, through the candidate endpoint. Either way it is remembered and
  // nothing links the pair automatically again.
  const notATransfer = useMutation({
    mutationFn: async (pair: TransferCandidateOut) => {
      if (pair.suggestion_id) {
        const { error: err } = await api.POST("/suggestions/{suggestion_id}/decide", {
          params: { path: { suggestion_id: pair.suggestion_id } },
          body: { decision: "reject", reject_scope: "exact" },
        });
        if (err) throw new Error(errorDetail(err));
        return;
      }
      const { error: err } = await api.POST("/matching/transfer-candidates/reject", {
        body: { outgoing_id: pair.outgoing_id, incoming_id: pair.incoming_id },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: refresh,
    onError: (e) => setError(e.message),
  });

  // A reconciliation adjustment needs review until it is explained (its
  // category changed or split away from expenses.reconciliation_adjustments)
  // or accepted as it is (decision 141). Accepting is recorded on the
  // reconciliation and audited, with an optional note.
  const [acceptNote, setAcceptNote] = useState("");
  const accept = useMutation({
    mutationFn: async () => {
      const note = acceptNote.trim();
      const { error: err } = await api.POST("/transactions/{tx_id}/accept-adjustment", {
        params: { path: { tx_id: t.id } },
        ...(note ? { body: { note } } : {}),
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      setPanel(null);
      setAcceptNote("");
      // The row's flag and every review count read the same predicate.
      qc.invalidateQueries({ queryKey: ["register"] });
      qc.invalidateQueries({ queryKey: ["needs-review"] });
      qc.invalidateQueries({ queryKey: ["search"] });
    },
    onError: (e) => setError(e.message),
  });

  const [override, setOverride] = useState<{ amount: string; date: string }>({
    amount: t.amount ?? "",
    date: t.date,
  });
  const overrideTx = useMutation({
    mutationFn: async () => {
      // Only what changed (#350); an amount is this register's leg, so it
      // names the account — on a transfer instance that picks the side.
      const changed = overrideBody(t, override);
      if (Object.keys(changed).length === 0) return; // nothing changed: no edit, no pin
      const body = changed.amount === undefined ? changed : { ...changed, account: accountPath };
      const { error: err } = await api.PATCH("/transactions/{tx_id}", {
        params: { path: { tx_id: t.id } },
        body,
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setPanel(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  const markPaid = useMutation({
    mutationFn: async (postedId: string) => {
      const { error: err } = await api.POST("/matching/match", {
        body: { expected_id: t.id, posted_id: postedId },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setPanel(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });

  // The model's answer for this one row (#776). Only rows with one account
  // and one category can take one; the server skips the others, so they are
  // not offered it. A row with no category offers "Send to AI for
  // categorization" beside its decisions; a row that has one offers
  // "Recategorize with AI" in its More actions menu instead (#1046), so a
  // filed row is not crowded with a button it rarely needs.
  const hasOrdinaryCategory =
    t.split_lines === 0 &&
    !t.merge &&
    !t.is_transfer &&
    !t.securities_trade &&
    !t.value_change &&
    !t.starting_balance &&
    !t.balance_adjustment;
  const canAskAi = aiConfigured && hasOrdinaryCategory && (t.status === "pending" || t.status === "posted");
  const offerConfirmCategory =
    hasOrdinaryCategory && !uncategorized && t.status === "pending" && t.origin === "import" &&
    (t.category_source === "ai" || t.category_source === "rule" || t.category_source === "deterministic");
  const offerSendToAi = canAskAi && uncategorized;
  const offerRecategorizeWithAi = canAskAi && !uncategorized;
  const [asked, setAsked] = useState<AskResult | null>(null);
  const askModel = useMutation({
    mutationFn: () => askAi([t.id]),
    onSuccess: (out) => {
      const result = out.results[0];
      if (!result) return;
      setError(null);
      setAsked(result);
      const now = result.current_id ?? t.id;
      onAiResult?.(now, result);
      // A posted row is corrected, not edited: its replacement offers Undo,
      // as it does after a correction made by hand (#541).
      if (result.outcome === "changed" && now !== t.id) onCorrected?.(now, categoryValue);
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  const shownAiResult = aiResult ?? asked;

  const autoLinked = t.is_transfer && t.origin === "system";
  // A split loan payment (DESIGN §3.3, decision 62) is a transfer that ALSO
  // books an interest/fee remainder to a category. The select shows the
  // counterparty account; the remainder posting is shown under it, never
  // hidden behind the [account] value.
  const splitRemainder =
    t.is_transfer && t.remainder_amount != null && t.category_path
      ? { amount: t.remainder_amount, category: t.category_path }
      : null;
  // A merge's record is booked to the merge, not a category it was given.
  const provenance = t.category_source && !t.merge ? PROVENANCE[t.category_source] : null;

  // The "more actions" menu: everything that is not a decision the row is
  // waiting for.
  const actions: {
    key: string;
    label: string;
    onSelect: () => void;
    destructive?: boolean;
    disabled?: boolean;
    /** A Hint beside the item: what choosing it does. */
    hint?: string;
  }[] = [];
  if (t.status === "posted" && !voided && !t.value_change && !t.securities_trade &&
      !t.starting_balance && !t.opening_balance && !t.balance_adjustment && panel !== "posted-edit")
    actions.push({ key: "posted-edit", label: "Edit transaction…", onSelect: () => open("posted-edit") });
  // A transfer made by hand that no bank row backs (#1186, decision 230) is
  // edited from either account's register, and both legs move together: in
  // place while it is expected or pending, through the reviewed correction
  // above once posted.
  const editableTransfer = t.transfer_editable && (t.status === "expected" || t.status === "pending");
  if (editableTransfer && !voided && panel !== "edit")
    actions.push({ key: "edit", label: "Edit transaction…", onSelect: () => open("edit") });
  // A link that asks for the edit form (`&edit=1`) opens it once, on a row
  // that has one: the same two cases the menu offers Edit for.
  const editOffered = !voided && (editableTransfer || (unscheduled && handEntry));
  const startedEditing = useRef(false);
  useEffect(() => {
    if (!startEditing || startedEditing.current || !editOffered) return;
    startedEditing.current = true;
    setPanel("edit");
  }, [startEditing, editOffered]);
  // A pending row entered by hand, by a person or an API token alike (#1186):
  // it posts when someone says so. A bank's pending row posts when the bank
  // posts it.
  if (t.status === "pending" && (t.origin === "human" || t.origin === "agent"))
    actions.push({ key: "post", label: "Post", disabled: postTx.isPending, onSelect: () => postTx.mutate() });
  if (canSplit(t) && panel !== "split")
    actions.push({ key: "split", label: "Split…", onSelect: () => open("split") });
  if (offerConfirmCategory)
    actions.push({
      key: "confirm-category",
      label: "Confirm category",
      hint: "Keep this category when the bank posts the transaction.",
      disabled: recategorize.isPending,
      onSelect: () => recategorize.mutate(categoryValue),
    });
  if (offerRecategorizeWithAi)
    actions.push({
      key: "recategorize-ai",
      label: "Recategorize with AI",
      hint: "Send this transaction to the AI model you set up to choose its category again. Its payee, description and amount are sent to it.",
      disabled: askModel.isPending,
      onSelect: () => askModel.mutate(),
    });
  // A row that should not count is voided (#637, decision 174).
  if (canVoid(t) && panel !== "void")
    actions.push({ key: "void", label: "Void…", onSelect: () => open("void") });
  if (voided)
    actions.push({
      key: "restore",
      label: "Restore",
      disabled: restoreTx.isPending,
      onSelect: () => restoreTx.mutate(),
    });
  if (t.has_linked_originals)
    actions.push({
      key: "unlink",
      label: "Unlink transfer",
      onSelect: () => {
        if (window.confirm("Unlink this transfer? The original bank rows come back.")) unlink.mutate();
      },
    });
  if (isInstance) {
    actions.push({
      key: "override",
      label: "Override",
      onSelect: () => {
        setOverride({ amount: t.amount ?? "", date: t.date });
        open("override");
      },
    });
    actions.push({ key: "paid", label: "Mark paid", onSelect: () => open("paid") });
    actions.push({
      key: "skip",
      label: "Skip",
      destructive: true,
      onSelect: () => {
        if (window.confirm("Skip this occurrence? It will not come back.")) voidTx.mutate();
      },
    });
  }
  // Every expected row no schedule made waits for a bank row: a hand entry,
  // and a manual import's uncleared row too. Each can be marked paid against
  // the bank's row or deleted; only a hand entry is edited here.
  if (unscheduled) {
    if (handEntry && !editableTransfer) actions.push({ key: "edit", label: "Edit", onSelect: () => open("edit") });
    actions.push({ key: "paid", label: "Mark paid", onSelect: () => open("paid") });
    actions.push({
      key: "delete",
      label: "Delete",
      destructive: true,
      onSelect: () => {
        if (window.confirm("Delete this entry? It was never in the balance; Purser keeps it in the history as void."))
          voidTx.mutate();
      },
    });
  }

  const tags: ReactNode[] = [];
  if (t.status === "pending") tags.push(<Badge key="pending" variant="amber">Pending</Badge>);
  if (t.status === "void" && !voided) tags.push(<Badge key="void">Void</Badge>);
  if (voided)
    tags.push(
      <ExplainedTag
        key="voided"
        label="VOID"
        name="Voided"
        why="It counts zero, and no sync brings it back."
        action="Restore undoes it."
      />,
    );
  if (isInstance)
    tags.push(
      <ExplainedTag key="expected" label="Expected" why="Expected from a scheduled transaction; not in the balance yet" />,
    );
  else if (t.status === "expected" && !handEntry)
    tags.push(<ExplainedTag key="expected" label="Expected" why="Not in the balance until the bank's row matches it" />);
  if (handEntry)
    tags.push(
      <ExplainedTag key="hand" label="Manual entry" why="Not in the balance until the bank's row arrives and matches it" />,
    );
  // A pending transfer made by hand whose side on a fed account the bank has
  // not shown yet (#1186, the server's `unmatched`).
  if (t.unmatched === "transfer_side")
    tags.push(
      <ExplainedTag
        key="transfer-side"
        hint
        label="waiting for its bank row"
        why="This transfer counts on both accounts now. The bank's row joins it when it arrives"
      />,
    );
  // Who made a row, and when, is in its history (the History button, #981),
  // not a tag: a token is not known to be an agent.
  if (autoLinked)
    tags.push(<ExplainedTag key="linked" hint label="auto-linked" why="Purser linked the two bank rows of this transfer" />);
  if (t.schedule_pinned)
    tags.push(
      <ExplainedTag key="pinned" hint label="pinned" why="You edited this occurrence; the rule leaves it alone" />,
    );
  // Whether a row needs review, and why, is the server's call (decision
  // 141): the same predicate as ?needs_review=true and the Overview's counts.
  // It clears when the reason is gone.
  if (t.needs_review) tags.push(<ReviewTag key="review" reason={t.review_reason} />);
  // A split row seen from an account its [Account] line books to (#1042):
  // what that split entry waits for, or why it waits for nothing.
  const entryState = t.split_entry ? SPLIT_ENTRY_STATES[t.split_entry] : null;
  if (entryState)
    tags.push(<ExplainedTag key="split-entry" label={entryState.label} why={entryState.why} />);
  // A waiting "Split like last time?" card for this row (#1080): the tag
  // opens it here, as the suggestions inbox shows it.
  if (t.split_card_id)
    tags.push(
      <Explainer
        key="split-card"
        name="Split like last time?"
        body="Purser has a split ready for this row, copied from this payee's split closest in amount."
        action="Open it to accept, edit or reject it."
      >
        <button
          type="button"
          className="rounded-full border border-dashed border-border px-2 text-xs text-muted-foreground hover:border-foreground hover:text-foreground"
          aria-expanded={panel === "split-card"}
          onClick={() => (panel === "split-card" ? close() : open("split-card"))}
        >
          Split like last time?
        </button>
      </Explainer>,
    );

  // A transfer is named by its other account, from this account's side
  // (#1186): "Transfer to Savings", its payee or description under it. A
  // split or a merge that moves money between accounts keeps its payee: its
  // category cell says what it is.
  const transferName =
    t.is_transfer && t.transfer_account_path && t.split_lines === 0 && !t.merge
      ? transferLabel(pathName(t.transfer_account_path), direction)
      : null;
  const shownName = transferName ?? (t.payee || t.description || "—");
  const secondLine = transferName ? transferSecondLine(t, transferName) : t.payee ? t.description : null;
  let category: ReactNode;
  if (voided) {
    // A voided row counts zero and refuses edits until it is restored.
    category = (
      <span className="text-sm text-muted-foreground">
        {voidReasonLabel(t.void?.reason)}
        {t.void?.note ? `: ${t.void.note}` : ""}
      </span>
    );
  } else if (t.merge) {
    // A merge's record (#1042): the bank row that settles split entries.
    // Its category is equity.split_clearing, which is never shown: it reads
    // as the merge, with what it covers and Unmerge.
    category = <MergeRecordCell record={t.merge} currency={currency} name={name} />;
  } else if (t.value_change) {
    // An entry in a hand-valued asset's value (#566, #567): a change in value
    // (equity.revaluation) or money put in (equity.capital), corrected by
    // reversing it, so it has no category to pick.
    category = <ValueChangeCell t={t} />;
  } else if (t.opening_balance) {
    // An opening balance a file import recorded (#860): against
    // equity.opening_balances, like a starting balance, so it is neither
    // income nor spending and has no category to pick.
    category = (
      <Explainer
        focusable
        name="Opening balance"
        body="What the account held when the imported file began, as the file states it. It is neither spending nor income."
        action="To correct the account's balance, reconcile it to a statement."
      >
        <span className="text-sm text-muted-foreground">Opening balance</span>
      </Explainer>
    );
  } else if (t.starting_balance) {
    // The account's starting balance from the bank (#585, decision 123):
    // booked to the system account equity.opening_balances and kept in step
    // by Purser, so it has no category to pick.
    category = (
      <Explainer
        focusable
        name="Starting balance"
        body="What the account held before its first transaction, taken from the balance the bank reported. It is neither spending nor income. Purser lowers it by itself when older history is imported."
        action="To correct the account's balance, reconcile it to a statement."
      >
        <span className="text-sm text-muted-foreground">Starting balance</span>
      </Explainer>
    );
  } else if (t.balance_adjustment) {
    // Purser's post-sync balance true-up (#591, decision 119): cash put in
    // step with the broker's balance less its holdings.
    category = (
      <Explainer
        focusable
        name="Balance adjustment"
        body="Purser posted this after a sync so the account's cash plus its holdings equal the balance the broker reported (for example a buy the broker never sent as a row). It is neither spending nor income."
        action="Turn the balance true-up off in the account's settings to stop future ones."
      >
        <span className="text-sm text-muted-foreground">Balance adjustment (invested cash)</span>
      </Explainer>
    );
  } else if (t.securities_trade && t.securities_trade_locked) {
    // A recorded trade's cash (#390, decision 103): booked to the system
    // account equity.securities, it moves only with its trade.
    category = (
      <Explainer
        focusable
        name="Securities trade"
        body="The cash of a securities trade. It moves with the trade."
        action="To correct it, reverse the trade's position event (an agent's reverse_position_event, or the REST API) instead of editing this row."
      >
        <span className="text-sm text-muted-foreground">Securities trade</span>
      </Explainer>
    );
  } else if (t.split_lines > 0) {
    category = (
      <SplitCell
        t={t}
        accountPath={accountPath}
        currency={currency}
        open={panel === "split"}
        onToggle={() => (panel === "split" ? close() : open("split"))}
      />
    );
  } else {
    category = (
      <CategorySelect
        value={categoryValue}
        currentAccountPath={accountPath}
        direction={direction}
        securitiesTrade={(brokerageFeed && !t.is_transfer) || t.securities_trade}
        onChange={(next) => chooseCategory.mutate(next)}
        disabled={recategorize.isPending || chooseCategory.isPending || undoCorrection.isPending}
        aria-label={`Category for ${name}`}
        // Reads as text until hovered or focused; a row with no category
        // keeps its outline so it stands out.
        className={cn(
          "h-8 w-auto min-w-0 max-w-full cursor-pointer border-transparent bg-transparent px-1.5 text-sm hover:border-border focus-visible:border-border focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
          uncategorized && "border-border text-muted-foreground",
        )}
      />
    );
  }

  // The other side of the pair (#1229): its account and date, "from" it
  // when this row is the money in, "to" it when this row is the money out.
  const outgoingSide = candidate?.outgoing_id === t.id;
  const otherDescription = candidate
    ? outgoingSide
      ? candidate.incoming_description
      : candidate.outgoing_description
    : null;
  const otherAccount = candidate
    ? outgoingSide
      ? candidate.incoming_account_name
      : candidate.outgoing_account_name
    : null;
  const otherDate = candidate ? (outgoingSide ? candidate.incoming_date : candidate.outgoing_date) : null;
  const looksLike =
    otherAccount && otherDate
      ? `Looks like a transfer ${outgoingSide ? "to" : "from"} ${otherAccount} on ${formatDate(otherDate)}`
      : `Looks like a transfer${otherDescription ? `: ${otherDescription}` : ""}`;

  return (
    <>
      <tr
        id={`transaction-${t.id}`}
        className={cn("group align-top", (t.status === "void" || voided) && "opacity-50", panel && "bg-background")}
      >
        <Td className="whitespace-nowrap py-3 pl-4 text-muted-foreground sm:pl-6">{formatDate(t.date)}</Td>
        <Td className="py-3">
          <div className="flex min-w-0 flex-col gap-0.5">
            <span className="font-medium">{shownName}</span>
            {(secondLine || t.schedule_id) && (
              <span className="text-[13px] text-muted-foreground">
                {secondLine}
                {secondLine && t.schedule_id && " · "}
                {t.schedule_id && (
                  <Hint text="Expected from a scheduled transaction">
                    <Link to="/schedules" className="text-primary hover:underline">
                      scheduled
                    </Link>
                  </Hint>
                )}
              </span>
            )}
            {tags.length > 0 && <span className="mt-0.5 flex flex-wrap gap-1">{tags}</span>}
          </div>
        </Td>
        <Td className="py-2">
          <div className="flex min-w-0 flex-col items-start gap-1.5">
            <div className="flex max-w-full flex-wrap items-center gap-1.5">
              {category}
              {provenance && <ExplainedTag className="px-2 text-[11px]" {...provenance} />}
            </div>

            {candidate && (
              <div className="flex flex-col items-start gap-1">
                <Hint
                  focusable
                  text={`A ${formatMoney(candidate.amount, { currency })} row on another account, ${candidate.date_gap_days} day(s) apart${otherAccount && otherDescription ? `: ${otherDescription}` : ""}`}
                >
                  <span className="text-xs text-muted-foreground">{looksLike}</span>
                </Hint>
                <span className="flex flex-wrap gap-1.5">
                  <DecisionButton primary disabled={confirmTransfer.isPending} onClick={() => open("link")}>
                    Link transfer…
                  </DecisionButton>
                  <Hint text="These two rows are never linked automatically">
                    <DecisionButton disabled={notATransfer.isPending} onClick={() => notATransfer.mutate(candidate)}>
                      Not a transfer
                    </DecisionButton>
                  </Hint>
                </span>
              </div>
            )}

            {match && (
              <div className="flex flex-col items-start gap-1">
                <span className="text-xs text-muted-foreground">
                  Matches the expected {match.expected_payee ?? match.expected_description ?? "row"},{" "}
                  {formatMoney(match.expected_amount, { currency })} on {formatDate(match.expected_date)}
                </span>
                <span className="flex flex-wrap gap-1.5">
                  <DecisionButton primary disabled={confirmMatch.isPending} onClick={() => confirmMatch.mutate()}>
                    Match
                  </DecisionButton>
                  <DecisionButton disabled={rejectMatch.isPending} onClick={() => rejectMatch.mutate()}>
                    Not this one
                  </DecisionButton>
                </span>
              </div>
            )}

            {(t.review_reason === "reconciliation_adjustment" && panel !== "accept") || offerSendToAi ? (
              <span className="flex flex-wrap gap-1.5">
                {t.review_reason === "reconciliation_adjustment" && panel !== "accept" && (
                  <Hint text="The difference is right as it is: accept it, and it no longer needs review. To explain it instead, change its category or split it.">
                    <DecisionButton onClick={() => open("accept")}>Accept…</DecisionButton>
                  </Hint>
                )}
                {offerSendToAi && (
                  <Hint text="Send this transaction to the AI model you set up to choose its category. Its payee, description and amount are sent to it.">
                    <DecisionButton
                      aria-label={`Send ${name} to AI for categorization`}
                      disabled={askModel.isPending}
                      onClick={() => askModel.mutate()}
                    >
                      {askModel.isPending ? "Sending…" : "Send to AI for categorization"}
                    </DecisionButton>
                  </Hint>
                )}
              </span>
            ) : null}

            {correctedFrom && (
              <span className="flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
                <Hint focusable text="A posted row is never edited: Purser recorded a reversal and this corrected copy.">
                  <span>Changed from {categoryValueLabel(correctedFrom, pathName, direction)}</span>
                </Hint>
                ·
                <button
                  type="button"
                  className="font-medium text-primary hover:underline disabled:opacity-50"
                  disabled={undoCorrection.isPending}
                  aria-label={`Undo: back to ${categoryValueLabel(correctedFrom, pathName, direction)}`}
                  onClick={() => undoCorrection.mutate(correctedFrom)}
                >
                  Undo
                </button>
              </span>
            )}
            {askModel.isPending && !offerSendToAi ? (
              // Chosen from the menu, which has closed: the row says it is
              // waiting, as the inline button's label does.
              <span role="status" className="block text-xs text-muted-foreground">
                Asking the AI…
              </span>
            ) : (
              shownAiResult && (
                <span role="status" className="block text-xs text-muted-foreground">
                  {askResultText(shownAiResult, pathName, direction)}
                </span>
              )
            )}
            {ruleProposed && (
              <span className="block text-xs text-muted-foreground">
                Marked as a securities trade. A rule for rows like this one is waiting in{" "}
                <Link to="/needs-attention" className="underline">
                  Needs attention
                </Link>
                .
              </span>
            )}
            {splitRemainder && (
              <Explainer
                focusable
                name="Split loan payment"
                body="Both bank legs stay exact; this interest/fee remainder books to the category."
              >
                <span className="flex items-center gap-1 text-xs text-muted-foreground">
                  <Badge>split</Badge>
                  <span>{formatMoney(splitRemainder.amount, { currency })}</span>
                  <span className="max-w-40 truncate">{pathName(splitRemainder.category)}</span>
                </span>
              </Explainer>
            )}
          </div>
        </Td>
        <Td className={cn("whitespace-nowrap py-3 text-right font-medium", credit && "text-success")}>
          {formatMoney(t.amount, { currency, signDisplay: credit ? "always" : "auto" })}
          {voided && t.void?.amount != null && (
            <span className="block text-xs font-normal text-muted-foreground">
              was {formatMoney(t.void.amount, { currency })}
            </span>
          )}
        </Td>
        <Td className="whitespace-nowrap py-3 text-right text-muted-foreground">{fifth}</Td>
        <Td className="py-2 pr-4 sm:pr-6">
          <div className="flex items-center justify-end gap-0.5">
            <RowHistoryButton t={t} />
            {actions.length > 0 && (
              <Menu>
                <MenuTrigger asChild>
                  <Button
                    ref={moreButton}
                    size="sm"
                    variant="ghost"
                    className="h-8 w-8 px-0 text-muted-foreground"
                    aria-label={`More actions for ${name}`}
                  >
                    <MoreHorizontal aria-hidden="true" className="h-4 w-4" />
                  </Button>
                </MenuTrigger>
                <MenuContent>
                  {actions.map((a, i) => (
                    <Fragment key={a.key}>
                      {a.destructive && i > 0 && !actions[i - 1].destructive && <MenuSeparator />}
                      {a.hint ? (
                        // Beside the item, so it never covers the next one.
                        <Hint side="left" text={a.hint}>
                          <MenuItem destructive={a.destructive} disabled={a.disabled} onSelect={a.onSelect}>
                            {a.label}
                          </MenuItem>
                        </Hint>
                      ) : (
                        <MenuItem destructive={a.destructive} disabled={a.disabled} onSelect={a.onSelect}>
                          {a.label}
                        </MenuItem>
                      )}
                    </Fragment>
                  ))}
                </MenuContent>
              </Menu>
            )}
          </div>
        </Td>
      </tr>

      {panel === "accept" && (
        <PanelRow>
          <form
            aria-label="Accept the reconciliation adjustment"
            className="flex flex-wrap items-center gap-2 text-sm"
            onSubmit={(e) => {
              e.preventDefault();
              accept.mutate();
            }}
          >
            <span className="text-muted-foreground">
              Accept this adjustment of {formatMoney(t.amount, { currency })} as it is? Purser records who
              accepted it and when.
            </span>
            <Input
              className="h-8 w-full sm:w-72"
              aria-label="Why the adjustment is right (optional)"
              placeholder="Why it is right (optional)"
              maxLength={200}
              value={acceptNote}
              onChange={(e) => setAcceptNote(e.target.value)}
            />
            <Button size="sm" type="submit" disabled={accept.isPending}>
              Accept adjustment
            </Button>
            <Button size="sm" type="button" variant="ghost" onClick={close}>
              Cancel
            </Button>
          </form>
        </PanelRow>
      )}
      {panel === "void" && (
        <PanelRow>
          <VoidForm
            t={t}
            accountPath={accountPath}
            currency={currency}
            onCancel={close}
            onDone={() => {
              close();
              refresh();
            }}
          />
        </PanelRow>
      )}
      {panel === "override" && (
        <PanelRow>
          <form
            aria-label="Override this occurrence"
            className="flex flex-wrap items-center gap-2 text-sm"
            onSubmit={(e) => {
              e.preventDefault();
              overrideTx.mutate();
            }}
          >
            <span className="text-muted-foreground">This occurrence only:</span>
            <Input
              className="h-8 w-32"
              aria-label="Amount"
              inputMode="decimal"
              value={override.amount}
              onChange={(e) => setOverride({ ...override, amount: e.target.value })}
            />
            <Input
              className="h-8 w-40"
              type="date"
              aria-label="Date"
              value={override.date}
              onChange={(e) => setOverride({ ...override, date: e.target.value })}
            />
            <Button size="sm" type="submit" disabled={overrideTx.isPending}>
              Save
            </Button>
            <Button size="sm" type="button" variant="ghost" onClick={close}>
              Cancel
            </Button>
          </form>
        </PanelRow>
      )}
      {panel === "posted-edit" && (
        <PanelRow>
          <EditPosted t={t} accountPath={accountPath} initialCategory={editCategory} onReload={() => { close(); refresh(); }} onDone={(receipt) => { onEditApplied?.(receipt); close(); refresh(); }} onCancel={close} />
        </PanelRow>
      )}
      {panel === "edit" && (
        <PanelRow>
          <EditHandEntry t={t} accountPath={accountPath} onDone={() => { close(); refresh(); }} onCancel={close} />
        </PanelRow>
      )}
      {panel === "split-card" && t.split_card_id && (
        <PanelRow>
          <SplitCardPanel
            cardId={t.split_card_id}
            onDecided={() => {
              close();
              refresh();
            }}
          />
        </PanelRow>
      )}
      {panel === "split" && (
        <PanelRow>
          {/* #804 adds each saved account line's state (waiting, backed,
              backed automatically with Detach) inside the editor, under the
              line; nothing here changes for it. */}
          <SplitEditor
            txId={t.id}
            isSplit={t.split_lines > 0}
            onEditApplied={onEditApplied}
            reviewHistoricalEdit={t.status === "posted" && t.split_lines > 0}
            amount={t.amount}
            accountPath={accountPath}
            category={t.category_path}
            currency={currency}
            onClose={close}
            onDone={refresh}
          />
        </PanelRow>
      )}
      {panel === "link" && candidate && (
        <PanelRow>
          <LinkRuleOptions
            ids={[candidate.outgoing_id, candidate.incoming_id]}
            label="Link transfer"
            busy={confirmTransfer.isPending}
            onLink={(flags) =>
              confirmTransfer.mutateAsync({
                outgoing_id: candidate.outgoing_id,
                incoming_id: candidate.incoming_id,
                ...flags,
              })
            }
            onCancel={close}
          />
        </PanelRow>
      )}
      {panel === "partners" && partners && (
        <PanelRow>
          <TransferPartners
            rowId={t.id}
            accountName={pathName(partners.target)}
            currency={currency}
            found={partners}
            busy={linkPartner.isPending || recategorize.isPending}
            onLink={(otherId, flags) => linkPartner.mutateAsync({ otherId, flags })}
            onNone={() => {
              close();
              recategorize.mutate(`[${partners.target}]`);
            }}
            onCancel={close}
          />
        </PanelRow>
      )}
      {panel === "paid" && noFeed && (
        <PanelRow>
          <div role="group" aria-label={`Mark ${name} paid`} className="flex flex-wrap items-center gap-2 text-sm">
            <span className="text-muted-foreground">
              This account has no bank feed, so there is no bank row to match. Paid posts this as entered,{" "}
              {formatMoney(t.amount, { currency })} on {formatDate(t.date)}, and it counts in the balance now.
            </span>
            <Button size="sm" disabled={paidAsEntered.isPending} onClick={() => paidAsEntered.mutate()}>
              Paid
            </Button>
            <Button size="sm" type="button" variant="ghost" onClick={close}>
              Cancel
            </Button>
          </div>
        </PanelRow>
      )}
      {panel === "paid" && !noFeed && (
        <PanelRow>
          <PaidPicker
            accountPath={accountPath}
            currency={currency}
            around={t.date}
            onPick={(id) => markPaid.mutate(id)}
            onCancel={close}
          />
        </PanelRow>
      )}
      {error && (
        <tr>
          <Td colSpan={REGISTER_COLUMNS}>
            <ErrorText>{error}</ErrorText>
          </Td>
        </tr>
      )}
    </>
  );
}

/** "Transfer to X" when X has rows of exactly the opposite amount (#798,
 * decision 241): nearest first, the nearest picked; linking it shows the
 * link's options ("Link these automatically from now on"). None records a
 * transfer to X without linking a row. */
function TransferPartners({
  rowId,
  accountName,
  currency,
  found,
  busy,
  onLink,
  onNone,
  onCancel,
}: {
  rowId: string;
  accountName: string;
  currency?: string | null;
  found: TransferPartnersOut;
  busy: boolean;
  onLink: (otherId: string, flags: LinkFlags) => Promise<string | null | undefined>;
  onNone: () => void;
  onCancel: () => void;
}) {
  const days = (n: number) => (n === 1 ? "1 day" : `${n} days`);
  const [picked, setPicked] = useState(found.rows[0]?.id ?? "");
  const choice = useId();
  return (
    <div className="space-y-2 text-sm">
      <p>
        {accountName} has {found.rows.length === 1 ? "a row" : "rows"} of the same amount. Link this to
        one?
      </p>
      <ul className="space-y-1">
        {found.rows.map((row) => (
          <li key={row.id}>
            <label className="flex flex-wrap items-center gap-2">
              <input
                type="radio"
                name={choice}
                checked={picked === row.id}
                onChange={() => setPicked(row.id)}
              />
              <span>
                {formatDate(row.date)} · {row.payee || row.description || "no description"} ·{" "}
                {formatMoney(row.amount, { currency })} · {days(row.days_apart)} apart
              </span>
            </label>
          </li>
        ))}
      </ul>
      {picked && (
        <LinkRuleOptions
          key={picked}
          ids={[rowId, picked]}
          label="Link"
          busy={busy}
          onLink={(flags) => onLink(picked, flags)}
        />
      )}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="outline" disabled={busy} onClick={onNone}>
          None, record a transfer to {accountName}
        </Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

/** A full-width row under a register row, holding the panel it opened. */
function PanelRow({ children }: { children: ReactNode }) {
  return (
    <tr className="bg-background">
      <Td colSpan={REGISTER_COLUMNS} className="px-4 pb-4 pt-1 sm:pl-24 sm:pr-6">
        {children}
      </Td>
    </tr>
  );
}

/** Edit a hand entry before the bank's row arrives (#824), or a hand-made
 * transfer no bank row backs while it is expected or pending (#1186): its
 * date, payee, description and amount, in place (DESIGN §4). Only what
 * changed is sent; an amount names this account, the side a transfer's
 * amount is, and both legs of a transfer move. The server refuses an amount
 * whose sign would reverse a transfer, and its words are shown. The
 * category changes from the row's picker. */
function EditHandEntry({
  t,
  accountPath,
  onDone,
  onCancel,
}: {
  t: TransactionOut;
  accountPath: string;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState({
    date: t.date,
    payee: t.payee ?? "",
    description: t.description ?? "",
    amount: t.amount != null ? moneyEditText(t.amount) : "",
  });
  const [error, setError] = useState<string | null>(null);
  const amountValid = /^-?\d{1,16}(\.\d{1,4})?$/.test(draft.amount.trim()) && moneySign(draft.amount.trim()) !== 0;
  const save = useMutation({
    mutationFn: async () => {
      const body: components["schemas"]["TransactionUpdate"] = {};
      if (draft.date && draft.date !== t.date) body.date = draft.date;
      if (draft.payee.trim() !== (t.payee ?? "")) body.payee = draft.payee.trim();
      if (draft.description.trim() !== (t.description ?? "")) body.description = draft.description.trim();
      const amount = draft.amount.trim();
      if (t.amount == null || moneyEditText(t.amount) !== amount) {
        body.amount = amount;
        body.account = accountPath;
      }
      if (Object.keys(body).length === 0) return;
      const { error: err } = await api.PATCH("/transactions/{tx_id}", {
        params: { path: { tx_id: t.id } },
        body,
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: onDone,
    onError: (e) => setError(e.message),
  });
  return (
    <form
      aria-label="Edit this entry"
      className="flex flex-wrap items-end gap-2 text-sm"
      onSubmit={(e) => {
        e.preventDefault();
        if (amountValid) save.mutate();
      }}
    >
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Date
        <Input className="h-8 w-40" type="date" value={draft.date} onChange={(e) => setDraft({ ...draft, date: e.target.value })} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Payee
        <Input className="h-8 w-48" value={draft.payee} onChange={(e) => setDraft({ ...draft, payee: e.target.value })} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Description
        <Input
          className="h-8 w-56"
          value={draft.description}
          onChange={(e) => setDraft({ ...draft, description: e.target.value })}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Amount (negative is money out)
        <Input
          className="h-8 w-32 text-right"
          inputMode="decimal"
          aria-invalid={!amountValid}
          value={draft.amount}
          onChange={(e) => setDraft({ ...draft, amount: e.target.value })}
        />
      </label>
      <Button size="sm" type="submit" disabled={!amountValid || save.isPending}>
        Save
      </Button>
      <Button size="sm" type="button" variant="ghost" onClick={onCancel}>
        Cancel
      </Button>
      {error && <ErrorText>{error}</ErrorText>}
    </form>
  );
}
