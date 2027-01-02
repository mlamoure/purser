import { useAgentUi } from "../../agent-ui/AgentProvider";
import { AgentLiveTag, PreviousValue } from "../../agent-ui/LiveRow";
import { pickedItem, usePickable } from "../../agent-ui/Pickable";
import { TransactionPin } from "../../agent-ui/TransactionPins";
import { transactionLabel } from "../../agent-ui/labels";
import type { AgentMode, Filters } from "../../agent-ui/types";
import { useLiveHighlight } from "../../agent-ui/useLiveHighlight";
/* One row of a register (#112, restyled in #824): date, payee (a transfer
 * reads "Transfer to X" / "Transfer from X", its payee or memo under
 * it, #1186) with what is worth knowing about the row as badges under it, the
 * category cell with the row's tags (#1728) and the
 * decisions the row is waiting for, the amount, the balance (or, in a list
 * across every account, the account), the row's History (#981) and a "more
 * actions" menu. Panels a row
 * opens (the split editor, voiding it, an override, accepting an adjustment,
 * editing a manual transaction or a manual transfer, "Mark paid") open in a
 * full-width row under it.
 *
 * Shared by the account register and the Transactions page (#825) through
 * RegisterTable. */

import { Fragment, useEffect, useId, useRef, useState, type ButtonHTMLAttributes, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { dropSavedTransferPair } from "../../lib/savedTransferPairs";
import { RowTransferFinder, sideOf } from "./RowTransferFinder";
import { CalendarClock, MoreHorizontal } from "lucide-react";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { invalidateBalanceChart } from "../../lib/accountChart";
import { askAi, askResultText, type AskResult } from "../../lib/categorize";
import { formatDate } from "../../lib/dates";
import { compareMoney, formatEstimate, formatMoney, moneyEditText, moneySign, negateMoney } from "../../lib/money";
import { accountNamesQuery, categoryValueLabel, transferLabel, usePathNames } from "../../lib/names";
import { isHandEntry, registerRowTiming } from "../../lib/registerViews";
import { splitCard, splitSummary, type SplitPresentationLine } from "../../lib/splits";
import { sameTags, tagIds, type TagBrief } from "../../lib/tags";
import { transferSecondLine } from "../../lib/transfers";
import { cn, overrideBody } from "../../lib/utils";
import CategorySelect, { SECURITIES_TRADE_VALUE } from "../CategorySelect";
import { LinkRuleOptions, type LinkFlags } from "../LinkRule";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "../Menu";
import { PayeeInput } from "../PayeeInput";
import type { BankTextAnswer } from "../BankTextOffer";
import PaidPicker from "../PaidPicker";
import { differenceBody, MatchDecision, useChoicePreview, useDifferenceChoice } from "../MatchDecision";
import {
  MatchFigures,
  RecommendedChip,
  RecommendedMatchBody,
  RecommendedSplitBody,
  RecommendedTransferBody,
  matchSubject,
  matchWords,
  splitWords,
  transferWords,
} from "../Recommended";
import { SplitCardBody } from "../SplitCard";
import SplitEditor from "../SplitEditor";
import { DetailCard, Explainer, Hint } from "../Tooltip";
import { Badge, Button, ErrorText, Input, Td } from "../ui";
import { EditPosted, type EditReceipt } from "./EditPosted";
import { ClearingIndicator } from "./ClearingIndicator";
import { MergeRecordCell, SPLIT_ENTRY_STATES } from "./Merge";
import { EstimatedAmount } from "../EstimatedAmount";
import { TagLabels } from "../TagLabels";
import { TagsField } from "../TagsField";
import { RowHistoryButton } from "./RowHistory";
import { SplitCardPanel } from "./SplitCardPanel";
import { TransferClearingBadge, TransferClearingDetails } from "./TransferClearing";
import { VoidForm, canVoid } from "./VoidForm";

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
  const accounts = useQuery(accountNamesQuery).data;
  const elsewhere = !!t.split_account_path && t.split_account_path !== accountPath;
  const sides = t.transfer_clearing?.sides.filter((side) => side.line != null);
  const names = new Map<string, string>();
  const stateWords = { cleared: "Cleared", waiting: "Waiting", not_tracked: "Not tracked" } as const;
  const lines: SplitPresentationLine[] | undefined = sides && t.split_brief?.length
    ? [
      ...t.split_brief.filter((line) => !line.target.startsWith("[")),
      ...sides.map((side) => {
        const path = accounts?.find((account) => account.id === side.account_id)?.path ?? side.account_id;
        names.set(path, side.account_name);
        const amount = negateMoney(side.amount);
        const line = t.split_brief?.find((l) => l.target === `[${path}]` && compareMoney(l.amount, amount) === 0);
        return { target: `[${path}]`, amount, unbacked: false, confirmation: stateWords[side.state], tags: line?.tags };
      }),
    ] : t.split_brief;
  const name = (path: Parameters<typeof pathName>[0]) => path && names.get(path) || pathName(path);
  const summary = splitSummary({ ...t, split_brief: lines }, name, currency);
  const card = splitCard({ ...t, split_brief: lines }, name, elsewhere ? accountPath : null);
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
  // (a badge under the payee, #1042).
  if (t.transfer_clearing !== undefined || !t.split_unbacked || t.split_entry) return cell;
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {cell}
      <ExplainedBadge
        variant="amber"
        label="no bank transaction yet"
        why="An account line of this split is a split entry still waiting for its account's bank transaction."
        action="When it arrives Purser matches it, or offers it in Needs attention; several entries for one bank transaction are matched in that account's register."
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

/** A quiet badge whose meaning is its tooltip (an Explainer: `name`, which
 * defaults to the label, `why` and the optional `action`; a Hint with
 * `hint`) and, for a screen reader, part of its name (as "Needs review"
 * carries its reason). Tab reaches it, so a keyboard opens the tooltip. */
function ExplainedBadge({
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

/** The calendar icon before a scheduled row's payee (#1485, decision 411):
 * an occurrence of a schedule, or the bank row that paid one. Its tooltip
 * says which and how often, and whether the person edited the occurrence;
 * it is a link to the schedule's editor. */
export function ScheduleIcon({ t }: { t: TransactionOut }) {
  const schedule = t.schedule;
  if (!schedule) return null;
  // A bank row that settled an occurrence, or an occurrence posted as paid.
  const paid = !t.schedule_id || t.status === "posted";
  return (
    <Explainer
      name={`${paid ? "Paid" : "Expected from"} ${schedule.name} (${schedule.cadence})`}
      body={
        t.schedule_pinned
          ? "You edited this occurrence: the schedule's changes leave it alone."
          : paid
            ? "This row paid one of the schedule's occurrences."
            : "One of the schedule's occurrences."
      }
      action="Click to open the schedule."
    >
      <Link
        to={`/schedules?edit=${schedule.id}`}
        aria-label={`Scheduled: ${schedule.name}`}
        className="mr-1.5 inline-flex shrink-0 items-center rounded-sm align-[-2px] text-primary hover:text-primary/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <CalendarClock className="h-[15px] w-[15px]" aria-hidden="true" />
      </Link>
    </Explainer>
  );
}

/** Transfers, trade cash and asset value entries never split. */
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
    (t.status === "posted" || t.status === "pending")
  );
}

const REVIEW_REASONS: Record<
  NonNullable<TransactionOut["review_reason"]>,
  { label: string; what: string; action: string }
> = {
  uncategorized: {
    label: "no category",
    what: "A bank transaction with no category.",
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
export function ReviewBadge({ reason }: { reason?: TransactionOut["review_reason"] }) {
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

export type RegisterRowProps = {
  t: TransactionOut;
  /** The account the row is seen from: the register's, or the row's own in
   * a list across every account. */
  accountPath: string;
  registerAccountId?: string;
  agentFilters?: Filters;
  /** The register account's currency (USD when unknown). */
  currency?: string | null;
  /** Transfer pairs a save just answered (decision 242): the saved row's
   * recommendation until its own card (`t.transfer_card`) exists. */
  savedPairs?: TransferCandidateOut[];
  proposed: MatchOut[];
  /** The register is a brokerage account whose holdings come from the feed:
   * its category picker offers "Securities trade" (#591, decision 119). */
  brokerageFeed?: boolean;
  /** The account the row is seen from has no bank feed (Cash): no bank row
   * will come to pay an expected row, so Mark paid posts it as entered
   * (#1186), and no words of the row speak of one (#1665). */
  noFeed?: boolean;
  /** A transfer whose other account has a bank feed: a bank row will come
   * there, so Mark paid finds it instead of posting (#1609). */
  otherSideFed?: boolean;
  /** The row's own account (a split's, seen from one of its lines too) is a
   * loan or property with a feed (`staysPending`): an entry there is never posted by hand, so the
   * lender's own row can still match it (#1660). */
  staysPending?: boolean;
  showClearing?: boolean;
  /** Open the row's edit form when it is first shown (a link's `&edit=1`,
   * #1188): only on a row that offers it, a manual transaction or a manual
   * transfer no bank row backs. */
  startEditing?: boolean;
  onEditApplied?: (receipt: EditReceipt) => void;
  /** A person matched this row: what the answer said about the bank's text,
   * the bank row it is about, and the schedule's name (#1622). */
  onMatched?: (match: MatchedText) => void;
  /** Shown under the row, where the match was made. */
  notice?: ReactNode;
  /** An AI provider is configured, so the row can be sent to the AI. */
  aiConfigured?: boolean;
  /** The fifth column: the running balance (the register), or the row's
   * account (a list across every account, #825). */
  fifth?: ReactNode;
  /** A cell before the others: the row's checkbox while selecting (#1590),
   * null for a row that has none. Omitted, there is no such column. */
  lead?: ReactNode;
  threadPin?: string;
};

/** A match a person made in the register. */
export type MatchedText = { posted_id: string; label: string; answer: BankTextAnswer };

type Panel = "clearing" | "split" | "split-card" | "match" | "void" | "override" | "paid" | "find-payment" | "find-transfer" | "row-transfers" | "accept" | "edit" | "partners" | "link" | "posted-edit" | null;

export function RegisterRow({
  t,
  accountPath,
  registerAccountId,
  agentFilters,
  brokerageFeed = false,
  noFeed = false,
  otherSideFed = false,
  staysPending = false,
  showClearing = false,
  startEditing = false,
  currency,
  savedPairs = [],
  proposed,
  onEditApplied,
  onMatched,
  notice,
  aiConfigured = false,
  fifth,
  lead,
  threadPin,
}: RegisterRowProps) {
  const columns = REGISTER_COLUMNS + (showClearing ? 1 : 0) + (lead !== undefined ? 1 : 0);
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
  const toggleClearing = () => (panel === "clearing" ? close() : open("clearing"));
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
  // The row's open transfer card (decision 417), or the pair a save just
  // answered for it (decision 242).
  const candidate: TransferCandidateOut | undefined =
    t.transfer_card ?? savedPairs.find((c) => c.outgoing_id === t.id || c.incoming_id === t.id);
  // A pair picked in Find transfer… (a row with no inline recommendation).
  const [foundPair, setFoundPair] = useState<TransferCandidateOut>();
  const linkPair = candidate ?? foundPair;
  const match = proposed.find((m) => m.posted_id === t.id);
  const handEntry = isHandEntry(t);
  const isInstance = t.status === "expected" && !!t.schedule_id;
  const enteredFlat = t.status === "pending" && !!t.schedule_id && !t.is_transfer && t.split_lines === 0;
  const unscheduled = !t.schedule_id && (
    t.status === "expected" || (handEntry && t.waiting_for_bank)
  );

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
  const [correctedFrom, setCorrectedFrom] = useState<string>();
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
      if (t.status === "posted" && data?.category_path !== categoryValue) setCorrectedFrom(categoryValue);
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
    !t.waiting_for_bank && (t.status === "posted" || t.status === "pending") && !t.is_transfer && t.split_lines === 0;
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
      setCorrectedFrom(undefined);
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

  // This match's difference, changed in the row's panel (#1836).
  const [choice, setChoice] = useDifferenceChoice(panel === "match" ? (match?.id ?? null) : null);
  const { current: choiceDrawn } = useChoicePreview(match?.id, choice);
  const confirmMatch = useAction(async () => {
    const res = await api.POST("/matching/{match_id}/confirm", {
      params: { path: { match_id: match?.id ?? "" } },
      ...(choice.category ? { body: differenceBody(choice) } : {}),
    });
    if (!res.error)
      onMatched?.({ posted_id: t.id, label: match?.expected_payee || match?.schedule_name || name, answer: res.data?.bank_text });
    return res;
  });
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
  // to match, so the expected row posts as entered. On a loan or property
  // with a feed the server enters it as pending instead (#1660).
  const paidAsEntered = useMutation({
    mutationFn: async () => {
      const { error: err } = entersPaid
        ? await api.POST("/expected/{transaction_id}/settle", { params: { path: { transaction_id: t.id } }, body: {} })
        : await api.POST("/transactions/{tx_id}/post", { params: { path: { tx_id: t.id } } });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setPanel(null);
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  const enter = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/expected/{transaction_id}/enter", {
        params: { path: { transaction_id: t.id } },
      });
      if (err) throw new Error(errorDetail(err));
      return data?.status;
    },
    onSuccess: refresh,
    onError: (e: Error) => setError(e.message),
  });
  const skip = useAction(() =>
    api.POST("/expected/{transaction_id}/skip", { params: { path: { transaction_id: t.id } } }),
  );
  // Delete an unentered manual transaction.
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
    onSuccess: (_rule, pair) => {
      dropSavedTransferPair(qc, pair);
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
    onSuccess: (_done, pair) => {
      dropSavedTransferPair(qc, pair);
      refresh();
    },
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
      const { data, error: err } = panel === "find-transfer"
        ? await api.POST("/expected/{transaction_id}/link", {
            params: { path: { transaction_id: t.id } },
            body: { posted_id: postedId },
          })
        : await api.POST("/matching/match", {
            body: { expected_id: t.id, posted_id: postedId },
          });
      if (err) throw new Error(errorDetail(err));
      onMatched?.({ posted_id: postedId, label: name, answer: data?.bank_text });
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
  const canAskAi = aiConfigured && hasOrdinaryCategory && !t.waiting_for_bank &&
    (t.status === "pending" || t.status === "posted");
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
      if (result.outcome === "changed" && t.status === "posted") setCorrectedFrom(categoryValue);
      refresh();
    },
    onError: (e) => setError(e.message),
  });
  const shownAiResult = asked;

  // A split loan payment (DESIGN §3.3, decision 62) is a transfer that ALSO
  // books an interest/fee remainder to a category. The select shows the
  // counterparty account; the remainder posting is shown under it, never
  // hidden behind the [account] value.
  const splitRemainder =
    t.is_transfer && t.remainder_amount != null && t.category_path
      ? { amount: t.remainder_amount, category: t.category_path }
      : null;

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
  if (t.transfer_clearing)
    actions.push({ key: "clearing", label: "Transfer details…", onSelect: () => open("clearing") });
  // A transfer made by hand that no bank row backs (#1186, decision 230) is
  // edited from either account's register, and both legs move together: in
  // place while it is expected or pending, through the reviewed correction
  // above once posted.
  const editableTransfer = t.transfer_editable && (t.status === "expected" || t.status === "pending");
  if (editableTransfer && t.status === "pending" && !voided)
    actions.push({ key: "find-transfer", label: "Find transfer", onSelect: () => open("find-transfer") });
  // A bank row with no inline recommendation (decision 417: rows show only
  // their open card) finds its pairs over its whole history on demand.
  if (
    !candidate && !voided && t.origin === "import" && !t.is_transfer && t.split_lines === 0 &&
    (t.status === "posted" || t.status === "pending") && !t.securities_trade && !t.value_change &&
    !t.starting_balance && !t.balance_adjustment
  )
    actions.push({ key: "row-transfers", label: "Find transfer…", onSelect: () => open("row-transfers") });
  if (editableTransfer && !voided && panel !== "edit")
    actions.push({ key: "edit", label: "Edit transaction…", onSelect: () => open("edit") });
  // A pending manual transaction is edited in place whether or not a bank row
  // will come for it; one that waits lists Edit beside Mark paid below.
  if ((enteredFlat || (handEntry && !unscheduled)) && !voided && panel !== "edit")
    actions.push({ key: "edit", label: "Edit", onSelect: () => open("edit") });
  // A link that asks for the edit form (`&edit=1`) opens it once, on a row
  // that has one: the same cases the menu offers Edit for.
  const editOffered = !voided && (editableTransfer || enteredFlat || handEntry);
  const startedEditing = useRef(false);
  useEffect(() => {
    if (!startEditing || startedEditing.current || !editOffered) return;
    startedEditing.current = true;
    setPanel("edit");
  }, [startEditing, editOffered]);
  const openPaid = () => open(noFeed && otherSideFed ? "find-transfer" : "paid");
  // On a loan or property with a feed Mark paid enters a planned bill, and
  // the lender's row, where there is one, is found by its own item.
  const entersPaid = staysPending && !t.is_transfer;
  const findRow = entersPaid
    ? { key: "find-payment", label: "Find payment", onSelect: () => open("find-payment") }
    : { key: "paid", label: "Mark paid", onSelect: openPaid };
  // A pending manual transaction that still awaits its bank row uses Mark paid.
  if (t.status === "pending" && !t.waiting_for_bank && !entersPaid && (t.origin === "human" || t.origin === "agent"))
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
      hint: "Send this transaction to the AI model you set up to choose its category again. Its payee, bank text and amount are sent to it.",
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
        if (window.confirm("Unlink this transfer? The original bank transactions come back.")) unlink.mutate();
      },
    });
  if (isInstance) {
    actions.push({ key: "enter", label: "Enter", disabled: enter.isPending, onSelect: () => enter.mutate() });
    actions.push({
      key: "override",
      label: "Override",
      onSelect: () => {
        setOverride({ amount: t.amount ?? "", date: t.date });
        open("override");
      },
    });
    if (entersPaid) actions.push({ key: "paid", label: "Mark paid", onSelect: openPaid });
    actions.push(findRow);
    actions.push({
      key: "skip",
      label: "Skip",
      destructive: true,
      onSelect: () => {
        if (window.confirm("Skip this occurrence? It will not come back.")) skip.mutate();
      },
    });
  }
  if ((enteredFlat && t.waiting_for_bank) || (entersPaid && t.status === "pending" && (enteredFlat || handEntry)))
    actions.push(findRow);
  // Every expected row no schedule made waits for a bank row: a manual transaction,
  // and a manual import's uncleared row too. Each can be marked paid against
  // the bank's row or deleted; only a manual transaction is edited here.
  if (unscheduled) {
    if (handEntry && !editableTransfer) actions.push({ key: "edit", label: "Edit", onSelect: () => open("edit") });
    actions.push(findRow);
    actions.push({
      key: "delete",
      label: "Delete",
      destructive: true,
      onSelect: () => {
        if (window.confirm("Delete this transaction? Purser keeps it in the history as void."))
          voidTx.mutate();
      },
    });
  }

  const badges: ReactNode[] = [];
  const late = t.register_state === "late" && !!t.schedule_id;
  const timing = registerRowTiming(t.register_state);
  if (t.status === "void" && !voided) badges.push(<Badge key="void">Void</Badge>);
  if (voided)
    badges.push(
      <ExplainedBadge
        key="voided"
        label="VOID"
        name="Voided"
        why="It counts zero, and no sync brings it back."
        action="Restore undoes it."
      />,
    );
  // Who made a row, how its category was chosen and who linked a transfer
  // are in its history (the History button, #981, #1484), not badges: a badge is
  // for what asks the person to act or changes the balance.
  // Whether a row needs review, and why, is the server's call (decision
  // 141): the same predicate as ?needs_review=true and the Overview's counts.
  // It clears when the reason is gone.
  if (t.needs_review) badges.push(<ReviewBadge key="review" reason={t.review_reason} />);
  // A split row seen from an account its [Account] line books to (#1042):
  // what that split entry waits for, or why it waits for nothing.
  const entryState = t.split_entry && (t.split_entry !== "waiting" || t.transfer_clearing === undefined)
    ? SPLIT_ENTRY_STATES[t.split_entry] : null;
  if (entryState)
    badges.push(<ExplainedBadge key="split-entry" label={entryState.label} why={entryState.why} />);

  // A transfer is named by its other account, from this account's side
  // (#1186): "Transfer to Savings", its payee or memo under it. A
  // split or a merge that moves money between accounts keeps its payee: its
  // category cell says what it is.
  const transferName =
    t.is_transfer && t.transfer_account_path && t.split_lines === 0 && !t.merge
      ? transferLabel(pathName(t.transfer_account_path), direction)
      : null;
  const shownName = transferName ?? (t.payee || t.description || "—");
  const agentUi = useAgentUi();
  const openedAgentRequest = useRef(false);
  const { props: pickable, element: pickElement } = usePickable<HTMLTableRowElement>(
    {
      kind: "transaction",
      transaction_id: t.id,
      ...(registerAccountId ? { account_id: registerAccountId } : {}),
      ...(agentFilters ? { filters: agentFilters } : {}),
    },
    transactionLabel(shownName, t.amount, t.date, currency),
  );
  const askAboutRow = (mode: AgentMode) => {
    const item = pickElement.current && pickedItem(pickElement.current);
    if (agentUi?.canAsk && item) {
      openedAgentRequest.current = true;
      agentUi.startConversation([item], mode, undefined, moreButton.current);
    }
  };
  // The row's second line is the person's memo (decision 413); the bank's
  // text is in the row's History.
  const secondLine = transferName ? transferSecondLine(t, transferName) : t.memo || null;
  // The transaction's own tags, then those only on its lines (#1728).
  const tags = [...(t.tags ?? []), ...(t.line_tags ?? [])];
  const shownSplit = t.split_lines ? splitSummary(t, pathName, currency) : null;
  const shownCategory = shownSplit
    ? shownSplit.lines || shownSplit.label
    : uncategorized ? "Uncategorized" : categoryValueLabel(categoryValue, pathName, direction);
  const amountOptions = { currency, signDisplay: credit ? "always" : "auto" } as const;
  const fields = {
    date: formatDate(t.date),
    name: shownName,
    description: secondLine,
    category: shownCategory,
    tags: tags.map((tag) => tag.name).join(", "),
    amount: (t.amount_estimated ? formatEstimate : formatMoney)(t.amount, amountOptions),
    balance: t.balance == null ? null : formatMoney(t.balance, { currency }),
  };
  const highlight = useLiveHighlight("transaction", t.id, fields, pickElement);
  let category: ReactNode;
  // A category select and a split's button start their text this far in, past
  // their border and padding; the tags under them start in line with it.
  let categoryInset = false;
  if (voided) {
    // A voided row counts zero and refuses edits until it is restored.
    const label = <span className="text-sm text-muted-foreground">Voided</span>;
    category = t.void?.note ? (
      <Explainer focusable name="Note" body={t.void.note}>
        {label}
      </Explainer>
    ) : (
      label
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
        body="Purser posted this after a sync so the account's cash plus its holdings equal the balance the broker reported (for example a buy the broker never sent as a transaction). It is neither spending nor income."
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
    categoryInset = true;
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
    categoryInset = true;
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

  const transferSide = candidate ? sideOf(candidate, t.id) : null;
  // A recommended split (#1486, decision 412): the open split card's lines,
  // previewed on hover and focus; a click opens the card. The server offers
  // none while a match is proposed for the row.
  const splitSource = t.split_card
    ? {
        date: t.split_card.copied_from_date,
        amount: t.split_card.copied_from_amount,
        payee: t.split_card.payee,
        schedule: t.split_card.schedule,
      }
    : null;

  const matchButtons = (
    <span className="flex flex-wrap gap-1.5">
      <DecisionButton primary disabled={confirmMatch.isPending || !choiceDrawn} onClick={() => confirmMatch.mutate()}>
        Match
      </DecisionButton>
      <DecisionButton disabled={rejectMatch.isPending} onClick={() => rejectMatch.mutate()}>
        Not this one
      </DecisionButton>
    </span>
  );

  const row = (
      <tr
        {...pickable}
        {...highlight?.props}
        id={`transaction-${t.id}`}
        className={cn("group relative align-top", (t.status === "void" || voided) && "opacity-50", timing?.shaded ? "bg-muted/35" : panel && "bg-background")}
      >
        {lead !== undefined && <Td className="py-3 pl-4 pr-0 sm:pl-6">{lead}</Td>}
        {showClearing && (
          <Td className={cn("py-3 pr-0", lead === undefined && "pl-4 sm:pl-6")}>
            <ClearingIndicator t={t} accountId={registerAccountId} noFeed={noFeed} />
          </Td>
        )}
        <Td className={cn("whitespace-nowrap py-3 text-muted-foreground", !showClearing && lead === undefined && "pl-4 sm:pl-6")}>
          {fields.date}
          {late && <span className="block text-xs font-medium text-muted-foreground">Late</span>}
          <PreviousValue previous={highlight?.previous("date")} current={fields.date} />
          {highlight?.agent && <div className="mt-1"><AgentLiveTag /></div>}
        </Td>
        <Td className={cn("py-3", t.transfer_clearing?.label && "max-sm:pb-10")}>
          <div className="flex min-w-0 flex-col gap-0.5">
            <span className="font-medium">
              <ScheduleIcon t={t} />
              <TransactionPin threadId={threadPin} payee={shownName} />
              {shownName}
              {timing && <span className="sr-only">. {timing.message}</span>}
            </span>
            <PreviousValue previous={highlight?.previous("name")} current={shownName} />
            {secondLine && <span className="text-[13px] text-muted-foreground">{secondLine}</span>}
            <PreviousValue previous={highlight?.previous("description")} current={secondLine} />
            {badges.length > 0 && <span className="mt-0.5 flex flex-wrap gap-1">{badges}</span>}
          </div>
        </Td>
        <Td className={cn("py-2", t.transfer_clearing?.label && "max-sm:pb-10")}>
          <div className="flex min-w-0 flex-col items-start gap-1.5">
            <div className="flex max-w-full flex-wrap items-center gap-1.5">
              {category}
              {t.transfer_clearing?.label && (
                <span className="max-sm:absolute max-sm:bottom-2 max-sm:left-4">
                  <TransferClearingBadge t={t} open={panel === "clearing"} onToggle={toggleClearing} />
                </span>
              )}
            </div>
            <PreviousValue previous={highlight?.previous("category")} current={fields.category} />
            <TagLabels tags={tags} className={categoryInset ? "pl-[11px]" : undefined} />
            <PreviousValue previous={highlight?.previous("tags")} current={fields.tags} />

            {t.split_card && splitSource && (
              <RecommendedChip
                label="Recommended split"
                words={splitWords(t.split_card.lines, splitSource, pathName, currency)}
                expanded={panel === "split-card"}
                onClick={() => (panel === "split-card" ? close() : open("split-card"))}
                card={
                  <RecommendedSplitBody
                    lines={t.split_card.lines}
                    accountPath={t.account_path}
                    source={splitSource}
                    currency={currency}
                    pathName={pathName}
                  />
                }
              />
            )}

            {candidate && transferSide && (
              <div className="flex flex-col items-start gap-1">
                <RecommendedChip
                  label="Recommended transfer"
                  words={transferWords(transferSide, currency)}
                  card={
                    <RecommendedTransferBody
                      side={transferSide}
                      currency={currency}
                    />
                  }
                />
                <span className="flex flex-wrap gap-1.5">
                  <DecisionButton primary disabled={confirmTransfer.isPending} onClick={() => open("link")}>
                    Link transfer…
                  </DecisionButton>
                  <Hint text="These two transactions are never linked automatically">
                    <DecisionButton disabled={notATransfer.isPending} onClick={() => notATransfer.mutate(candidate)}>
                      Not a transfer
                    </DecisionButton>
                  </Hint>
                </span>
              </div>
            )}

            {match && (
              <div className="flex flex-col items-start gap-1">
                <RecommendedChip
                  label="Recommended match"
                  words={matchWords(match, t.amount ?? "0", pathName, currency)}
                  expanded={panel === "match"}
                  onClick={() => {
                    if (panel === "match") close();
                    else open("match");
                  }}
                  card={
                    <RecommendedMatchBody
                      match={match}
                      amount={t.amount ?? "0"}
                      currency={currency}
                      pathName={pathName}
                    />
                  }
                />
                {panel !== "match" && matchButtons}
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
                  <Hint text="Send this transaction to the AI model you set up to choose its category. Its payee, bank text and amount are sent to it.">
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
                <span role="status" className="block max-w-44 text-xs text-muted-foreground sm:max-w-none">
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
          {t.amount_estimated ? <EstimatedAmount value={t.amount} source={t.amount_source} {...amountOptions} /> : fields.amount}
          <PreviousValue previous={highlight?.previous("amount")} current={fields.amount} />
          {voided && t.void?.amount != null && (
            <span className="block text-xs font-normal text-muted-foreground">
              was {formatMoney(t.void.amount, { currency })}
            </span>
          )}
        </Td>
        <Td className="whitespace-nowrap py-3 text-right text-muted-foreground">
          {fifth}
          <PreviousValue previous={highlight?.previous("balance")} current={fields.balance} />
        </Td>
        <Td className="py-2 pr-4 sm:pr-6">
          <div className="flex items-center justify-end gap-0.5">
            <RowHistoryButton t={t} />
            {(actions.length > 0 || agentUi?.canAsk) && (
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
                <MenuContent onCloseAutoFocus={(event) => {
                  if (openedAgentRequest.current) event.preventDefault();
                  openedAgentRequest.current = false;
                }}>
                  {agentUi?.canAsk && agentUi.summary && (
                    <>
                      <MenuItem onSelect={() => askAboutRow("question")}>Ask {agentUi.summary.agent.name} about this</MenuItem>
                      <MenuItem onSelect={() => askAboutRow("change")}>Have {agentUi.summary.agent.name} change this</MenuItem>
                      {actions.length > 0 && <MenuSeparator />}
                    </>
                  )}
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
  );

  return (
    <>
      <Hint text={timing?.message} announced>{row}</Hint>
      {isInstance && enter.data === "expected" && (
        <PanelRow columns={columns}>
          <p role="status" className="sticky left-4 w-fit max-w-[calc(100vw-4rem)] text-xs text-muted-foreground">
            Waiting for review of the proposed match.
          </p>
        </PanelRow>
      )}
      {panel === "accept" && (
        <PanelRow columns={columns}>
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
        <PanelRow columns={columns}>
          <VoidForm
            t={t}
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
        <PanelRow columns={columns}>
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
        <PanelRow columns={columns}>
          <EditPosted t={t} accountPath={accountPath} initialCategory={editCategory} onReload={() => { close(); refresh(); }} onDone={(receipt) => { onEditApplied?.(receipt); close(); refresh(); }} onNotesSaved={() => { close(); refresh(); }} onCancel={close} />
        </PanelRow>
      )}
      {panel === "edit" && (
        <PanelRow columns={columns}>
          <EditHandEntry t={t} accountPath={accountPath} onDone={() => { close(); refresh(); }} onCancel={close} />
        </PanelRow>
      )}
      {panel === "match" && match && (
        <PanelRow columns={columns}>
          <div className="flex flex-col gap-3 text-sm">
            <span className="text-muted-foreground">{matchSubject(match)}</span>
            <MatchDecision
              key={match.id}
              match={match}
              amount={t.amount ?? "0"}
              currency={currency}
              accountPath={t.account_path ?? accountPath}
              choice={choice}
              onChoice={setChoice}
            />
            <div className="max-w-lg">
              <MatchFigures match={match} amount={t.amount ?? "0"} currency={currency} />
            </div>
            {matchButtons}
          </div>
        </PanelRow>
      )}
      {panel === "split-card" && t.split_card_id && (
        <PanelRow columns={columns}>
          <SplitCardPanel
            cardId={t.split_card_id}
            onDecided={() => {
              close();
              refresh();
            }}
          />
        </PanelRow>
      )}
      {panel === "clearing" && t.transfer_clearing && (
        <PanelRow columns={columns}>
          <TransferClearingDetails t={t} accountId={registerAccountId} canEditSplit={t.split_lines > 0} onEditSplit={() => open("split")} />
        </PanelRow>
      )}
      {panel === "split" && (
        <PanelRow columns={columns}>
          {/* #804 adds each saved account line's state (waiting, backed,
              backed automatically with Detach) inside the editor, under the
              line; nothing here changes for it. */}
          <SplitEditor
            txId={t.id}
            isSplit={t.split_lines > 0}
            showDifference={t.status === "pending" || handEntry || !!t.schedule_id}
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
      {panel === "link" && linkPair && (
        <PanelRow columns={columns}>
          <LinkRuleOptions
            ids={[linkPair.outgoing_id, linkPair.incoming_id]}
            label="Link transfer"
            busy={confirmTransfer.isPending}
            onLink={(flags) =>
              confirmTransfer.mutateAsync({
                outgoing_id: linkPair.outgoing_id,
                incoming_id: linkPair.incoming_id,
                ...flags,
              })
            }
            onCancel={close}
          />
        </PanelRow>
      )}
      {panel === "row-transfers" && (
        <PanelRow columns={columns}>
          <RowTransferFinder
            rowId={t.id}
            currency={currency}
            busy={notATransfer.isPending}
            onLink={(pair) => {
              setFoundPair(pair);
              open("link");
            }}
            onReject={(pair) => notATransfer.mutate(pair)}
            onCancel={close}
          />
        </PanelRow>
      )}
      {panel === "partners" && partners && (
        <PanelRow columns={columns}>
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
      {panel === "paid" && (noFeed || entersPaid) && (
        <PanelRow columns={columns}>
          <div role="group" aria-label={`Mark ${name} paid`} className="flex flex-wrap items-center gap-2 text-sm">
            <span className="text-muted-foreground">
              {entersPaid ? (
                <>
                  Paid enters this as pending, {formatMoney(t.amount, { currency })} on {formatDate(t.date)}, and it
                  counts in the balance. It stays pending, so the lender's or bank's own transaction can still match it if one comes.
                </>
              ) : (
                <>
                  This account has no bank feed, so there is no bank transaction to match. Paid posts this as entered,{" "}
                  {formatMoney(t.amount, { currency })} on {formatDate(t.date)}, and it counts in the balance now.
                </>
              )}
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
      {((panel === "paid" && !noFeed && !entersPaid) || panel === "find-payment" || panel === "find-transfer") && (
        <PanelRow columns={columns}>
          <PaidPicker
            accountPath={panel === "find-payment" ? (t.split_account_path ?? accountPath) : accountPath}
            currency={currency}
            around={t.date}
            transferId={panel === "find-transfer" ? t.id : undefined}
            onPick={(id) => markPaid.mutate(id)}
            onCancel={close}
          />
        </PanelRow>
      )}
      {notice && <PanelRow columns={columns}>{notice}</PanelRow>}
      {error && (
        <tr>
          <Td colSpan={columns}>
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
                {formatDate(row.date)} · {row.payee || row.description || "no bank text"} ·{" "}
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
function PanelRow({ children, columns }: { children: ReactNode; columns: number }) {
  return (
    <tr className="bg-background">
      <Td colSpan={columns} className="px-4 pb-4 pt-1 sm:pl-24 sm:pr-6">
        {children}
      </Td>
    </tr>
  );
}

/** Edit a manual transaction before the bank's row arrives (#824), or a manual
 * transfer no bank row backs while it is expected or pending (#1186): its
 * date, payee, memo, tags and amount, in place (DESIGN §4). Only what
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
    memo: t.memo ?? "",
    amount: t.amount != null ? moneyEditText(t.amount) : "",
  });
  const [tags, setTags] = useState<readonly TagBrief[]>(t.tags ?? []);
  const [error, setError] = useState<string | null>(null);
  const amountValid = /^-?\d{1,16}(\.\d{1,4})?$/.test(draft.amount.trim()) && moneySign(draft.amount.trim()) !== 0;
  const save = useMutation({
    mutationFn: async () => {
      const body: components["schemas"]["TransactionUpdate"] = {};
      if (draft.date && draft.date !== t.date) body.date = draft.date;
      if (draft.payee.trim() !== (t.payee ?? "")) body.payee = draft.payee.trim();
      if (draft.memo.trim() !== (t.memo ?? "")) body.memo = draft.memo.trim();
      if (!sameTags(tags, t.tags ?? [])) body.tags = tagIds(tags);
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
        <PayeeInput className="h-8 w-48" account={accountPath} value={draft.payee} onChange={(payee) => setDraft({ ...draft, payee })} />
      </label>
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Memo
        <Input
          className="h-8 w-56"
          maxLength={500}
          value={draft.memo}
          onChange={(e) => setDraft({ ...draft, memo: e.target.value })}
        />
      </label>
      <TagsField label="Tags" className="w-64" boxClassName="min-h-8" value={tags} onChange={setTags} />
      <label className="flex flex-col gap-1 text-xs text-muted-foreground">
        Amount (negative is money out)
        <Input
          className="h-8 w-32 text-right"
          inputMode="decimal"
          aria-invalid={!amountValid}
          disabled={t.split_lines > 0}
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
