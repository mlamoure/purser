/** Suggestion cards (#236, decisions 57 and 67): one rendering of the
 * suggestions inbox — the MCP tools are the other. A card shows the headline,
 * where the suggestion came from and how sure Purser is, an evidence summary
 * that expands into the rows behind it, and the four decisions: accept as
 * shown, edit then accept, snooze, reject (this one / never for this pair).
 *
 * The card is kind-aware. A `schedule` suggestion accepts into an active
 * schedule. A `match` suggestion mirrors an
 * open match proposal (decision 86): the scheduled row against the bank row
 * and the difference in words; Confirm and Not this one each leave an Undo
 * (#705), and there is nothing to edit. A `transfer_pair` suggestion is a transfer
 * candidate (#386, decision 102): two bank rows of exactly opposite amounts
 * that nothing links on its own; Link as transfer opens the link's options
 * ("Link these automatically from now on", decision 241) and links them as
 * one transfer, reject remembers they are not one, and there is nothing to
 * edit. A `split`
 * suggestion (#590, decision 118) offers a new bank row its payee's last
 * split: accept applies the lines as shown, Edit opens the split editor
 * prefilled and accepts the edited lines; never applied on its own. A `trade_rule`
 * suggestion (#591, decision 119) — proposed when you mark a row as a
 * securities trade — accepts into a DRAFT categorize rule that marks rows
 * like it as a securities trade; activating it is the next step. A
 * `sign_change` card (#638, decision 165) is a problem, not an offer: the
 * bank re-sent transactions with the opposite sign; it shows the pairs and
 * what to do, and Acknowledge closes the episode. A
 * `split_backing` suggestion (#627, decision 180; #1042) offers a bank row
 * (or one day's rows from one sync) to settle a split entry still waiting
 * for it: Match to the split entry opens the same link options and settles
 * the entry, Not this one is remembered, and there is nothing to edit.
 *
 * Every card reads accounts and categories by name (#552): the server's
 * headline names them, and the card's own lines turn the draft's paths into
 * names with the #541 helpers. The draft keeps the paths accepting needs. */

import { useContext, useEffect, useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, errorDetail } from "../lib/api";
import { ATTENTION_KEY } from "../lib/attention";
import { absMoney, compareMoney, formatMoney, moneySign, negateMoney, percentOf, sumMoney } from "../lib/money";
import { formatDate } from "../lib/dates";
import type { components } from "../api/schema";
import { Badge, Button, ErrorText, Input, Label, Table, Td, Th } from "./ui";
import SplitEditor from "./SplitEditor";
import { DetailCard, Explainer, Hint } from "./Tooltip";
import { differenceBody, MatchDecision, useChoicePreview, useDifferenceChoice } from "./MatchDecision";
import { RecommendedSplitBody, RecommendedTransferBody } from "./Recommended";
import BankTextOffer, { type BankTextAnswer } from "./BankTextOffer";
import PaidPicker from "./PaidPicker";
import { EstimateText, EstimatedAmount } from "./EstimatedAmount";
import CategorySelect from "./CategorySelect";
import { PayeeInput } from "./PayeeInput";
import { LinkRuleOptions } from "./LinkRule";
import { accountNamesQuery, useAccountNames, usePathNames } from "../lib/names";
import MatchEvidence from "./MatchEvidence";
import { cadenceLabel } from "../pages/schedules/cadence";
import { AttentionMore, AttentionRow, AttentionRows } from "./AttentionRow";
import { MenuItem, MenuSeparator } from "./Menu";

export type SuggestionOut = components["schemas"]["SuggestionOut"];
type Decision = components["schemas"]["DecisionRequest"];
type DecisionOut = components["schemas"]["DecisionOut"];

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** A draft names its tags: "tag Lake house", "tags Lake house, Work". */
const tagWords = (tags: string[]) => `${tags.length === 1 ? "tag" : "tags"} ${tags.join(", ")}`;

function sourceLabel(source: string): string {
  if (source === "account_added") return "new account";
  if (source === "confirm") return "your confirm";
  if (source === "mark") return "your mark";
  return source;
}

function confidenceVariant(confidence: string | null): "green" | "amber" | "default" {
  if (confidence == null) return "default";
  const n = Number(confidence);
  return n >= 0.75 ? "green" : n >= 0.5 ? "amber" : "default";
}

type Occurrence = {
  date: string;
  amount: string;
  transaction_id: string | null;
  description?: string;
};

/** `total` is how many occurrences the card counts: a detected schedule
 * lists only its latest ones (#1189), and says so. */
function EvidenceTable({ id, total }: { id: string; total?: number }) {
  const detail = useQuery({
    queryKey: ["suggestion", id],
    queryFn: async () => {
      const { data, error } = await api.GET("/suggestions/{suggestion_id}", {
        params: { path: { suggestion_id: id } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const evidence = detail.data?.evidence as
    | {
        occurrences?: Occurrence[];
        gaps?: { median_days: number; misses: number; out_of_bucket: number };
        amount?: { cv: string };
      }
    | null
    | undefined;
  if (detail.error) return <ErrorText>{detail.error.message}</ErrorText>;
  if (detail.isLoading) return <p className="text-xs text-muted-foreground">Loading evidence…</p>;
  if (!evidence?.occurrences?.length)
    return <p className="text-xs text-muted-foreground">No occurrence history attached.</p>;
  const listed = evidence.occurrences.length;
  return (
    <div className="mt-2">
      {total != null && total > listed && (
        <p className="text-xs text-muted-foreground">{`The latest ${listed} of ${total} occurrences`}</p>
      )}
      <Table className="text-xs">
        <thead>
          <tr>
            <Th>Date</Th>
            <Th className="text-right">Amount</Th>
          </tr>
        </thead>
        <tbody>
          {evidence.occurrences.map((o) => (
            <tr key={`${o.date}-${o.transaction_id ?? o.amount}`}>
              <Td>
                {o.transaction_id ? (
                  <Link className="underline" to={`/selection?id=${o.transaction_id}`}>
                    {formatDate(o.date)}
                  </Link>
                ) : (
                  formatDate(o.date)
                )}
              </Td>
              <Td className="text-right">{formatMoney(o.amount)}</Td>
            </tr>
          ))}
        </tbody>
      </Table>
      {evidence.gaps && (
        <p className="mt-1 text-xs text-muted-foreground">
          Typical gap {evidence.gaps.median_days} days
          {evidence.gaps.misses ? ` · ${evidence.gaps.misses} skipped` : ""}
          {evidence.gaps.out_of_bucket ? ` · ${evidence.gaps.out_of_bucket} irregular` : ""}
          {evidence.amount
            ? ` · amount variability ${(Number(evidence.amount.cv) * 100).toFixed(0)}%`
            : ""}
        </p>
      )}
    </div>
  );
}

type Summary = {
  count?: number;
  first?: string | null;
  last?: string | null;
  amount_range?: { low: string; high: string } | null;
  cadence?: string | null;
  /** A proposing agent's note (#250): what it read, e.g. a statement line. */
  note?: string | null;
  latest_amount?: string | null;
  price_changed?: boolean;
  /** A detected schedule's charges before the latest one (#1189). */
  earlier_amount_range?: { low: string; high: string } | null;
  warning?: string;
  /** A trade_rule card's count as of its last mark (decision 234). */
  projected_matches?: number;
};

/** "Would link 4 transfers now": what the rule a card drafts would do if it
 * were active today, counted when the card was filed or last refreshed. A
 * card filed because the payee repeats may have nothing to act on yet. */
function RuleCountLine({ count, verb, noun }: { count?: number; verb: string; noun: string }) {
  if (count == null) return null;
  return (
    <p className="mt-1 text-xs">
      {count === 0
        ? `Nothing to ${verb} now; the rule would ${verb} the next one`
        : `Would ${verb} ${plural(count, noun)} now`}
    </p>
  );
}

function CardHeader({ suggestion }: { suggestion: SuggestionOut }) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className="min-w-0 grow break-words font-medium">
        <EstimateText text={suggestion.headline} />
      </span>
      <Badge>{sourceLabel(suggestion.source)}</Badge>
      {suggestion.confidence && (
        <Explainer
          focusable
          name="Pattern strength"
          body="A heuristic evidence score, not a probability that the suggestion is correct."
        >
          <Badge variant={confidenceVariant(suggestion.confidence)}>
            Pattern strength {Math.round(Number(suggestion.confidence) * 100)}/100
          </Badge>
        </Explainer>
      )}
      {suggestion.seen_count > 1 && (
        <Hint focusable text="Detector checks, not independent transactions">
          <span className="text-xs text-muted-foreground">checked {suggestion.seen_count} times</span>
        </Hint>
      )}
    </div>
  );
}

/** "3 occurrences from A to B · 15.99 · monthly · evidence" — the noun is
 * the kind's: detected occurrences, or the transfer pairs you confirmed. */
function EvidenceLine({ suggestion, noun }: { suggestion: SuggestionOut; noun: string }) {
  const [showEvidence, setShowEvidence] = useState(false);
  const summary = suggestion.evidence_summary as Summary;
  return (
    <>
      <p className="mt-1 text-xs text-muted-foreground">
        {summary.count ? `${summary.count} ${noun}` : "no history"}
        {summary.first && summary.last
          ? summary.first === summary.last
            ? ` on ${formatDate(summary.first)}`
            : ` from ${formatDate(summary.first)} to ${formatDate(summary.last)}`
          : ""}
        {summary.amount_range
          ? summary.amount_range.low === summary.amount_range.high
            ? ` · ${formatMoney(summary.amount_range.low)}`
            : ` · ${formatMoney(summary.amount_range.low)} to ${formatMoney(summary.amount_range.high)}`
          : ""}
        {summary.cadence ? ` · ${summary.cadence}` : ""}
        {" · "}
        <button className="underline" onClick={() => setShowEvidence((v) => !v)}>
          {showEvidence ? "hide evidence" : "evidence"}
        </button>
      </p>
      {summary.warning && <p className="mt-2 text-sm text-warning">{summary.warning}</p>}
      {summary.price_changed && (
        <p className="mt-2 text-sm text-warning">
          Recent amount changed to {formatMoney(summary.latest_amount)}. Verify the current price
          before creating a schedule.
        </p>
      )}
      {summary.note && (
        <p className="mt-1 text-xs">
          <span className="text-muted-foreground">Agent's note: </span>
          {summary.note}
        </p>
      )}
      {showEvidence && <EvidenceTable id={suggestion.id} total={summary.count} />}
    </>
  );
}

function useDecide(suggestionId: string, onSuccess: (data: DecisionOut) => void) {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const mutation = useMutation({
    mutationFn: async (body: Decision) => {
      const { data, error: err } = await api.POST("/suggestions/{suggestion_id}/decide", {
        params: { path: { suggestion_id: suggestionId } },
        body,
      });
      if (err) throw new Error(errorDetail(err));
      return data as DecisionOut;
    },
    onSuccess: (data) => {
      setError(null);
      qc.invalidateQueries({ queryKey: ["needs-review"] });
      qc.invalidateQueries({ queryKey: ["register"] });
      onSuccess(data);
    },
    onError: (e: Error) => setError(e.message),
  });
  return { decide: mutation, error, setError };
}

/** Reject asks which memory to keep: just this suggestion, or never again
 * for the pair (`reject_scope = counterparty`). */
function RejectButtons({
  pending,
  neverLabel,
  neverTitle,
  accountOnly,
  onReject,
  onCancel,
}: {
  pending: boolean;
  neverLabel: string;
  neverTitle: string;
  accountOnly?: boolean;
  onReject: (scope: "exact" | "counterparty") => void;
  onCancel: () => void;
}) {
  return (
    <>
      <p className="w-full text-xs text-muted-foreground">
        Reject this one remembers this pattern. {neverLabel} also suppresses future patterns
        for this account{accountOnly ? "" : " and payee"}. Neither changes bank transactions.
      </p>
      <Button size="sm" variant="destructive" disabled={pending} onClick={() => onReject("exact")}>
        Reject this one
      </Button>
      <Hint text={neverTitle}>
        <Button size="sm" variant="destructive" disabled={pending} onClick={() => onReject("counterparty")}>
          {neverLabel}
        </Button>
      </Hint>
      <Button size="sm" variant="ghost" onClick={onCancel}>
        Cancel
      </Button>
    </>
  );
}

export function SuggestionCard({
  suggestion,
  outcome,
  matchOffers,
  onDecided,
  onChosen,
}: {
  suggestion: SuggestionOut;
  /** A match decision made outside the card, such as a bulk confirmation. */
  outcome?: MatchOutcome;
  matchOffers?: MatchOffers;
  onDecided?: (outcome?: MatchOutcome, offers?: MatchOffers) => void;
  /** Whether a match card holds a category for its difference that is not
   * confirmed yet. */
  onChosen?: (chosen: boolean) => void;
}) {
  if (suggestion.kind === "schedule_update")
    return <ScheduleChangeCard suggestion={suggestion} onDecided={onDecided} />;
  if (suggestion.kind === "match")
    return (
      <MatchCard
        suggestion={suggestion}
        outcome={outcome}
        matchOffers={matchOffers}
        onDecided={onDecided}
        onChosen={onChosen}
      />
    );
  if (suggestion.kind === "transfer_pair")
    return <TransferPairCard suggestion={suggestion} onDecided={onDecided} />;
  if (suggestion.kind === "split")
    return <SplitCard suggestion={suggestion} onDecided={onDecided} />;
  if (suggestion.kind === "trade_rule")
    return <TradeRuleCard suggestion={suggestion} onDecided={onDecided} />;
  if (suggestion.kind === "sign_change")
    return <SignChangeCard suggestion={suggestion} onDecided={onDecided} />;
  if (suggestion.kind === "split_backing")
    return <SplitBackingCard suggestion={suggestion} onDecided={onDecided} />;
  return <ScheduleCard suggestion={suggestion} onDecided={onDecided} />;
}

const scheduleFields: Record<string, string> = {
  name: "Name",
  payee: "Payee",
  memo: "Memo",
  category_path: "Category",
  tags: "Tags",
  counterparty_account_id: "Other account",
  rrule: "Repeats",
  dtstart: "Starts from",
  timing_varies: "Timing varies",
  amount: "Amount",
  amount_from: "Amount",
  estimate_from: "Estimate from",
  autopost_policy: "When to enter",
  amount_match: "Amount match",
  within_amount: "Amount tolerance",
  within_percent: "Percent tolerance",
  match_days: "Days from expected date",
  payee_match: "Bank text match",
  payee_match_texts: "Bank text",
  lines: "Split lines",
  on_difference: "When the amount differs",
  difference_target: "Put the difference on",
};

/** The stored settings the two amount choices stand for (#1900): a card that
 * names a choice shows it alone. */
const AMOUNT_SETTINGS = [
  "amount_type", "estimate_basis", "estimate_window", "payment_amount", "later_estimate", "later_window",
];

/** The fields a schedule change shows, with an average and its count as one. */
function shownChanges({ current, proposed }: ScheduleChange) {
  const keys = new Set(Object.keys(proposed));
  keys.delete("date_type"); // still accepted, and changes nothing (decision 504)
  if (["amount_from", "estimate_from", "estimate_count"].some((key) => keys.has(key)))
    AMOUNT_SETTINGS.forEach((key) => keys.delete(key));
  if (keys.delete("estimate_count")) keys.add("estimate_from");
  const value = (from: Record<string, unknown>, field: string) =>
    field === "estimate_from" && from.estimate_count != null
      ? `${scheduleOptions.estimate_from.average} ${String(from.estimate_count)}`
      : from[field];
  return [...keys].map((field) => ({ field, before: value(current, field), after: value(proposed, field) }));
}

const scheduleOptions: Record<string, Record<string, string>> = {
  amount_from: {
    fixed: "Fixed amount", estimate: "Estimate", statement_balance: "Statement balance",
    current_balance: "Current balance", minimum_due: "Minimum due",
  },
  estimate_from: {
    last: "The last one", average: "Average of the last", last_year: "Same time last year",
    typed: "An amount you type", none: "No estimate",
  },
  autopost_policy: { auto_post: "On the due date", wait_for_match: "Wait for a match" },
  amount_match: { exact: "Exact amount", within: "Within a tolerance", any: "Any amount" },
  payee_match: { automatic: "Looks like the payee", contains: "Contains any of", equals: "Equals" },
  on_difference: {
    uncategorized: "Leave it uncategorized",
    line: "Add to a split line",
    category: "Add to a category",
    ask: "Ask",
  },
};

type ScheduleChange = {
  schedule_id: string;
  currency?: string;
  current: Record<string, unknown>;
  proposed: Record<string, unknown>;
};

function ScheduleChangeCard({
  suggestion, onDecided,
}: { suggestion: SuggestionOut; onDecided?: () => void }) {
  const draft = suggestion.draft as unknown as ScheduleChange;
  const summary = suggestion.evidence_summary as Summary;
  const name = usePathNames();
  const accounts = useQuery(accountNamesQuery);
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const { decide, error } = useDecide(suggestion.id, () => {
    void qc.invalidateQueries({ queryKey: ["schedule", draft.schedule_id] });
    void qc.invalidateQueries({ queryKey: ["schedules"] });
    onDecided?.();
  });
  const stale = error?.startsWith("schedule_change_withdrawn:");
  useEffect(() => {
    if (!stale) return;
    void qc.invalidateQueries({ queryKey: ATTENTION_KEY });
    void qc.invalidateQueries({ queryKey: ["suggestions"] });
  }, [qc, stale]);

  const targetName = (target: string) =>
    target.startsWith("[") && target.endsWith("]") ? name(target.slice(1, -1)) : name(target);

  const showValue = (field: string, value: unknown) => {
    if (value == null || value === "") return "None";
    const currency = draft.currency;
    if (field === "lines" && Array.isArray(value)) {
      const lines = value as { category: string | null; amount: string; memo?: string;
        takes_difference?: boolean; from_loan_terms?: boolean; tags?: string[] }[];
      return lines.length ? <ul className="space-y-1">
        {lines.map((line, i) => <li key={i}>
          {line.category ? targetName(line.category) : "None"} · {formatMoney(line.amount, { currency })}
          {line.memo ? ` · ${line.memo}` : ""}
          {line.tags?.length ? ` · ${tagWords(line.tags)}` : ""}
          {line.takes_difference ? " · Takes the difference" : ""}
          {line.from_loan_terms ? " · From loan terms" : ""}
        </li>)}
      </ul> : "None";
    }
    if (field === "tags" && Array.isArray(value)) return value.join(", ") || "None";
    if (field === "payee_match_texts" && Array.isArray(value)) {
      const texts = value as { text: string; anywhere: boolean }[];
      return texts.length ? <ul className="space-y-1">
        {texts.map(({ text, anywhere }, i) => <li key={i}>{text}{anywhere && " · Anywhere"}</li>)}
      </ul> : "None";
    }
    if (typeof value === "boolean") return value ? "Yes" : "No";
    if (typeof value !== "string" && typeof value !== "number") return "—";
    if (field === "amount" || field === "within_amount") return formatMoney(String(value), { currency });
    if (field === "within_percent") return `${value}%`;
    if (field === "dtstart") return formatDate(String(value));
    if (field === "category_path" || field === "difference_target") return targetName(String(value));
    if (field === "counterparty_account_id") {
      return accounts.data?.find((account) => account.id === value)?.name ?? "Account unavailable";
    }
    if (field === "rrule") return <>
      {cadenceLabel(String(value))}
      <code className="block whitespace-pre-wrap break-all text-xs text-muted-foreground">{value}</code>
    </>;
    return scheduleOptions[field]?.[value] ?? String(value);
  };

  const act = (decision: "accept" | "snooze" | "reject") =>
    decide.mutate({ decision, reject_scope: "exact" });

  const details = <>
      <Link className="break-words font-medium underline" to={`/schedules?schedule=${draft.schedule_id}`}>
        {suggestion.headline}
      </Link>
      <Table className="text-sm">
        <thead><tr><Th>Field</Th><Th>Current</Th><Th>Proposed</Th></tr></thead>
        <tbody>
          {shownChanges(draft).map(({ field, before, after }) => (
            <tr key={field}>
              <Th scope="row" className="whitespace-normal">
                {scheduleFields[field] ?? field.replaceAll("_", " ")}
              </Th>
              <Td className="break-words">{showValue(field, before)}</Td>
              <Td className="break-words">{showValue(field, after)}</Td>
            </tr>
          ))}
        </tbody>
      </Table>
      {summary.note && <p className="whitespace-pre-wrap break-words text-sm">{summary.note}</p>}
  </>;
  if (selection) {
    const result = decisionResult(decide);
    const fields = shownChanges(draft).map(({ field }) => scheduleFields[field] ?? field.replaceAll("_", " "));
    const name = suggestion.headline.replace(/^Proposed schedule change for /, "");
    return <>
      <AttentionRow id={suggestion.id} name={name}
        why={`${fields.join(", ")}${suggestion.source === "agent" ? " · suggested by your agent" : ""}`}
        result={result && <span role="status">{decide.variables?.decision === "accept" ? "Changes applied." : result}</span>}
        actions={!result && <>
          <Button size="sm" disabled={decide.isPending || stale} onClick={() => act("accept")}>Apply changes</Button>
          <Button size="sm" variant="outline" disabled={decide.isPending || stale} onClick={() => act("snooze")}>Snooze 30d</Button>
          <AttentionMore name={name}><MenuItem disabled={decide.isPending || stale} onSelect={() => act("reject")}>Reject</MenuItem></AttentionMore>
        </>}
        details={details}
      />
      {error && <ErrorText>{error.replace(/^schedule_change_withdrawn:\s*/, "")}</ErrorText>}
    </>;
  }
  return (
    <div className="space-y-3">
      {details}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={decide.isPending || stale} onClick={() => act("accept")}>
          Apply changes
        </Button>
        <Button size="sm" variant="ghost" disabled={decide.isPending || stale} onClick={() => act("snooze")}>
          Snooze 30d
        </Button>
        <Button size="sm" variant="ghost" disabled={decide.isPending || stale} onClick={() => act("reject")}>
          Reject
        </Button>
      </div>
      {error && <ErrorText>{error.replace(/^schedule_change_withdrawn:\s*/, "")}</ErrorText>}
    </div>
  );
}

type SplitBackingDraft = {
  split_transaction_id: string;
  split_account: string;
  split_date: string;
  payee: string | null;
  line_target: string;
  line_amount: string;
  account: string;
  rows: { id: string; date: string; amount: string; status: string }[];
  automatic: boolean;
};

/** A split_backing suggestion (#627, decision 180; #1042): a split entry (a
 * split's account line, counted on that account at once) still waiting for
 * its bank row, and the row on that account (or one day's rows from one
 * sync, which add up to it together) that may settle it. Purser matches a
 * row on its own only when it is certain; this card is the rest. Match to
 * the split entry settles it without rewriting the split (the money then
 * counts once); Not this one is remembered; snooze only hides the card.
 * Several entries for one row are merged in that account's register. */
function SplitBackingCard({
  suggestion,
  onDecided,
}: {
  suggestion: SuggestionOut;
  onDecided?: () => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const accountName = useAccountNames();
  const draft = suggestion.draft as unknown as SplitBackingDraft;
  const { decide, error } = useDecide(suggestion.id, () => {
    for (const key of ["suggestions", "register", "accounts", "transaction", "transfer-candidates"])
      qc.invalidateQueries({ queryKey: [key] });
    onDecided?.();
  });
  const several = draft.rows.length > 1;
  const [linking, setLinking] = useState(false);
  const details = <>
      {!selection && <CardHeader suggestion={suggestion} />}
      <p className="mt-1 text-xs text-muted-foreground">
        The split of {formatDate(draft.split_date)} on {accountName(draft.split_account)}
        {draft.payee ? ` (${draft.payee})` : ""} has a split entry on {accountName(draft.account)} of{" "}
        {formatMoney(negateMoney(draft.line_amount))}, waiting for its bank transaction.
      </p>
      <Table className="mt-2 text-xs">
        <thead>
          <tr>
            <Th>Bank transaction on {accountName(draft.account)}</Th>
            <Th>Status</Th>
            <Th className="text-right">Amount</Th>
          </tr>
        </thead>
        <tbody>
          {draft.rows.map((r) => (
            <tr key={r.id}>
              <Td>{formatDate(r.date)}</Td>
              <Td>{r.status}</Td>
              <Td className="text-right tabular-nums">{formatMoney(r.amount)}</Td>
            </tr>
          ))}
        </tbody>
      </Table>
      <p className="mt-1 text-xs text-muted-foreground">
        {several
          ? "These bank transactions arrived together and add up to the entry exactly. Match them and the money counts once."
          : "Its amount is exactly the entry's. Match it and the money counts once instead of twice."}
      </p>
      <Link
        className="mt-2 inline-block text-xs underline"
        to={`/selection?id=${draft.split_transaction_id}${draft.rows.map((r) => `&id=${r.id}`).join("")}`}
      >
        Inspect the split and {several ? "the bank transactions" : "the bank transaction"}
      </Link>
      {linking && (
        <div className="mt-3">
          <LinkRuleOptions
            ids={[draft.split_transaction_id, ...draft.rows.map((r) => r.id)]}
            label="Match to the split entry"
            busy={decide.isPending}
            onLink={async (flags) => {
              const out = await decide.mutateAsync({ decision: "accept", reject_scope: "exact", ...flags });
              return out.split_backing?.rule_id;
            }}
            onCancel={() => setLinking(false)}
          />
        </div>
      )}
  </>;
  if (selection) {
    const from = accountName(draft.split_account);
    const to = accountName(draft.account);
    const last = draft.rows.at(-1);
    const result = decisionResult(decide);
    const name = `${from} → ${to}`;
    return <>
      <AttentionRow id={suggestion.id} name={name}
        why={`Entered ${formatDate(draft.split_date)}${last ? ` · arrived ${formatDate(last.date)}` : ""}`}
        date={draft.split_date} amount={formatMoney(negateMoney(draft.line_amount))}
        result={result && <span role="status">{decide.variables?.decision === "accept" ? "Matched to the split entry." : result}</span>}
        actions={!result && <>
          <Button size="sm" disabled={decide.isPending}
            onClick={() => { setLinking(true); selection.setOpen(suggestion.id); }}>Match to the split entry…</Button>
          <Button size="sm" variant="outline" disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "reject", reject_scope: "exact" })}>Not this one</Button>
          <SuggestionMore name={name} decide={decide} />
        </>}
        details={details}
      />
      {error && <ErrorText>{error}</ErrorText>}
    </>;
  }
  return (
    <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
      {details}
      <div className="mt-3 flex flex-wrap gap-2">
        {!linking && (
          <Hint text="The bank transaction becomes the split entry's record on that account, without changing the split">
            <Button size="sm" disabled={decide.isPending} onClick={() => setLinking(true)}>
              Match to the split entry…
            </Button>
          </Hint>
        )}
        <Button
          size="sm"
          variant="ghost"
          disabled={decide.isPending}
          onClick={() => decide.mutate({ decision: "snooze", reject_scope: "exact" })}
        >
          Snooze 30d
        </Button>
        <Hint text="Remembered: this bank transaction is never matched to that split entry, by a card or on its own">
          <Button
            size="sm"
            variant="destructive"
            disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "reject", reject_scope: "exact" })}
          >
            Not this one
          </Button>
        </Hint>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

type SplitDraft = {
  transaction_id: string;
  template_id: string | null;
  /** A schedule's lines (#1079) instead of a template: the schedule and the
   * difference from its lines' total, placed on a line. */
  schedule_id?: string | null;
  schedule?: string | null;
  difference?: string | null;
  account: string;
  date: string;
  amount: string;
  template_amount: string | null;
  payee: string | null;
  lines: { target: string; amount: string; memo: string | null; backing_ids: string[] }[];
};

/** A recommended split (#590, named so since #1486) for a new bank row
 * from a payee you (or your agent) split before for a close amount. The lines
 * are that split's, with the difference in amount on its largest category line;
 * an account line names the one bank row that backs it exactly, when there
 * is one. Accept splits the row as shown; Edit opens the split editor; reject
 * is remembered (or never for this payee); snooze only hides the card. */
function SplitCard({
  suggestion,
  onDecided,
}: {
  suggestion: SuggestionOut;
  onDecided?: () => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const pathName = usePathNames();
  const draft = suggestion.draft as unknown as SplitDraft;
  const [rejecting, setRejecting] = useState(false);
  const [editing, setEditing] = useState(false);
  const decided = () => {
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    qc.invalidateQueries({ queryKey: ["register"] });
    qc.invalidateQueries({ queryKey: ["accounts"] });
    onDecided?.();
  };
  const { decide, error } = useDecide(suggestion.id, decided);
  const lineName = (target: string) =>
    /^\[(.*)\]$/.test(target) ? `To ${pathName(target.slice(1, -1))}` : pathName(target);

  const rejectChoices = (
    <RejectButtons
      pending={decide.isPending}
      neverLabel="Never for this payee"
      neverTitle="Never suggest splitting this payee's rows on this account again"
      onReject={(scope) => decide.mutate({ decision: "reject", reject_scope: scope })}
      onCancel={() => setRejecting(false)}
    />
  );
  const details = <>
      {!selection && <CardHeader suggestion={suggestion} />}
      <p className="mt-1 text-xs text-muted-foreground">
        {formatMoney(draft.amount)} on {pathName(draft.account)} · {formatDate(draft.date)}
        {draft.payee ? ` · ${draft.payee}` : ""}
        {draft.schedule_id
          ? ` · the lines of the schedule ${draft.schedule ?? ""}${
              moneySign(draft.difference) !== 0
                ? `, ${formatMoney(draft.difference)} different`
                : ""
            }`
          : draft.template_amount
            ? ` · last time ${formatMoney(draft.template_amount)}`
            : ""}
      </p>
      <Table className="mt-2 text-xs">
        <thead>
          <tr>
            <Th>Line</Th>
            <Th className="text-right">Amount</Th>
            <Th>Backed by</Th>
          </tr>
        </thead>
        <tbody>
          {draft.lines.map((l, i) => (
            <tr key={i}>
              <Td>
                {lineName(l.target)}
                {l.memo ? <span className="text-muted-foreground"> · {l.memo}</span> : null}
              </Td>
              <Td className="text-right">{formatMoney(l.amount)}</Td>
              <Td className="text-muted-foreground">
                {/^\[.*\]$/.test(l.target)
                  ? l.backing_ids.length
                    ? `${l.backing_ids.length} bank transaction${l.backing_ids.length === 1 ? "" : "s"}`
                    : "none yet"
                  : ""}
              </Td>
            </tr>
          ))}
        </tbody>
      </Table>
      <Link className="mt-2 inline-block text-xs underline" to={`/selection?id=${draft.transaction_id}`}>
        Inspect the transaction
      </Link>
      {editing && (
        <div className="mt-3">
          <SplitEditor
            txId={draft.transaction_id}
            amount={draft.amount}
            accountPath={draft.account}
            isSplit={false}
            initialLines={draft.lines.map((l) => ({
              category: l.target,
              amount: l.amount,
              memo: l.memo ?? "",
              backing: l.backing_ids,
            }))}
            onSave={async (lines) => {
              await decide.mutateAsync({
                decision: "edit_then_accept",
                reject_scope: "exact",
                edits: {
                  lines: lines.map((l) => ({
                    target: l.category,
                    amount: l.amount,
                    memo: l.memo ?? null,
                    backing_ids: l.backing_ids ?? [],
                  })),
                },
              });
            }}
            onClose={() => setEditing(false)}
          />
        </div>
      )}
  </>;
  if (selection) {
    const result = decisionResult(decide);
    const name = draft.payee || pathName(draft.account);
    return <>
      <AttentionRow id={suggestion.id} name={name}
        why={`Split into ${plural(draft.lines.length, "line")}`}
        result={result && <span role="status">{decide.variables?.decision.includes("accept") ? "Split applied." : result}</span>}
        actions={!result && <>
          <Button size="sm" disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}>Split like this</Button>
          <Button size="sm" variant="outline" onClick={() => {
            setRejecting(false);
            setEditing(true);
            selection.setOpen(suggestion.id);
          }}>Edit…</Button>
          <SuggestionMore name={name} decide={decide} onReject={() => {
            setEditing(false);
            setRejecting(true);
            selection.setOpen(suggestion.id);
          }} />
        </>}
        details={<>
          {details}
          {rejecting && !result && <div className="flex flex-wrap gap-2">{rejectChoices}</div>}
        </>}
      />
      {error && <ErrorText>{error}</ErrorText>}
    </>;
  }
  return (
    <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
      {details}
      <div className="mt-3 flex flex-wrap gap-2">
        {!rejecting && !editing && (
          <>
            <DetailCard
              card={
                <RecommendedSplitBody
                  lines={draft.lines}
                  accountPath={draft.account}
                  source={{ amount: draft.template_amount, payee: draft.payee, schedule: draft.schedule }}
                  pathName={pathName}
                />
              }
            >
              <Button
                size="sm"
                disabled={decide.isPending}
                onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}
              >
                Split like this
              </Button>
            </DetailCard>
            <Button size="sm" variant="outline" onClick={() => setEditing(true)}>
              Edit…
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={decide.isPending}
              onClick={() => decide.mutate({ decision: "snooze", reject_scope: "exact" })}
            >
              Snooze 30d
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setRejecting(true)}>
              Reject
            </Button>
          </>
        )}
        {rejecting && rejectChoices}
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

type TransferPairDraft = {
  outgoing_id: string;
  incoming_id: string;
  from_account: string;
  to_account: string;
  amount: string;
  outgoing_date: string;
  incoming_date: string;
  date_gap_days: number;
  outgoing_description: string | null;
  incoming_description: string | null;
};

/** A transfer_pair suggestion (#386): money leaving one of your accounts
 * and the same amount arriving in another within a few days, with nothing
 * in the bank text, a rule or a schedule to link them on its own. Link as
 * transfer opens the link's options (its rule, decision 241) and links them
 * as one transfer; "Not a transfer" is remembered, so no rule or keyword
 * ever links these two rows automatically; snooze only hides the card. */
function TransferPairCard({
  suggestion,
  onDecided,
}: {
  suggestion: SuggestionOut;
  onDecided?: () => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const accountName = useAccountNames();
  const draft = suggestion.draft as unknown as TransferPairDraft;
  const accounts = useQuery(accountNamesQuery);
  const currency = accounts.data?.find((account) => account.path === draft.from_account)?.currency;
  const [rejecting, setRejecting] = useState(false);
  const [linking, setLinking] = useState(false);
  const { decide, error } = useDecide(suggestion.id, () => {
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    qc.invalidateQueries({ queryKey: ["rules"] });
    qc.invalidateQueries({ queryKey: ["transfer-candidates"] });
    qc.invalidateQueries({ queryKey: ["register"] });
    onDecided?.();
  });
  const gap =
    draft.date_gap_days === 0
      ? "same day"
      : `${draft.date_gap_days} day${draft.date_gap_days === 1 ? "" : "s"} apart`;

  const details = <>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="font-semibold">Possible transfer</h4>
        <Badge>Equal and opposite amounts</Badge>
      </div>
      <p className="mt-1 text-xs text-muted-foreground">{gap}</p>
      <MatchEvidence rows={[
        { source: "Leaves", date: draft.outgoing_date, description: <><strong>{accountName(draft.from_account)}</strong><br />{draft.outgoing_description}</>, amount: formatMoney(negateMoney(draft.amount), { currency }) },
        { source: "Arrives", date: draft.incoming_date, description: <><strong>{accountName(draft.to_account)}</strong><br />{draft.incoming_description}</>, amount: formatMoney(draft.amount) },
      ]} />
      <Link
        className="mt-2 inline-block text-xs underline"
        to={`/selection?id=${draft.outgoing_id}&id=${draft.incoming_id}`}
      >
        Inspect both transactions
      </Link>
      <p className="mt-2 text-xs text-muted-foreground">
        Equal amounts and nearby dates do not prove a transfer. Check both transactions' bank text;
        purchases, refunds and investment allocations can coincide.
      </p>
      <p className="mt-1 text-xs text-muted-foreground">
        Linking combines these transactions as one transfer. You can unlink it in the account register.
      </p>

      {linking && (
        <div className="mt-3">
          <LinkRuleOptions
            ids={[draft.outgoing_id, draft.incoming_id]}
            label="Link as transfer"
            busy={decide.isPending}
            onLink={async (flags) => {
              const out = await decide.mutateAsync({ decision: "accept", reject_scope: "exact", ...flags });
              return out.transfer?.rule_id;
            }}
            onCancel={() => setLinking(false)}
          />
        </div>
      )}
  </>;
  if (selection) {
    const name = `${accountName(draft.from_account)} → ${accountName(draft.to_account)}`;
    const result = decisionResult(decide);
    return <>
      <AttentionRow id={suggestion.id} name={name}
        why={`Left ${formatDate(draft.outgoing_date)} · arrived ${formatDate(draft.incoming_date)}`}
        date={draft.outgoing_date} amount={formatMoney(draft.amount, { currency })}
        result={result && <span role="status">{decide.variables?.decision === "accept" ? "Linked as transfer." : result}</span>}
        actions={!result && <>
          <Button size="sm" disabled={decide.isPending} onClick={() => { setLinking(true); selection.setOpen(suggestion.id); }}>Link as transfer…</Button>
          <Button size="sm" variant="outline" disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "reject", reject_scope: "exact" })}>Not a transfer</Button>
          <SuggestionMore name={name} decide={decide} />
        </>}
        details={details}
      />
      {error && <ErrorText>{error}</ErrorText>}
    </>;
  }
  return (
    <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
      {details}
      <div className="mt-3 flex flex-wrap gap-2">
        {!rejecting && !linking && (
          <>
            <DetailCard
              card={
                <RecommendedTransferBody
                  side={{
                    direction: "to",
                    account: accountName(draft.to_account),
                    date: draft.incoming_date,
                    text: draft.incoming_description,
                    amount: draft.amount,
                  }}
                  currency={currency}
                />
              }
            >
              <Button size="sm" disabled={decide.isPending} onClick={() => setLinking(true)}>
                Link as transfer…
              </Button>
            </DetailCard>
            <Button
              size="sm"
              variant="ghost"
              disabled={decide.isPending}
              onClick={() => decide.mutate({ decision: "snooze", reject_scope: "exact" })}
            >
              Snooze 30d
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setRejecting(true)}>
              Reject
            </Button>
          </>
        )}
        {rejecting && (
          <>
            <Hint text="Never link these two transactions automatically — no rule or keyword will">
              <Button
                size="sm"
                variant="destructive"
                disabled={decide.isPending}
                onClick={() => decide.mutate({ decision: "reject", reject_scope: "exact" })}
              >
                Not a transfer
              </Button>
            </Hint>
            <Button size="sm" variant="ghost" onClick={() => setRejecting(false)}>
              Cancel
            </Button>
          </>
        )}
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

export type MatchDraft = {
  expected_id: string;
  posted_id: string;
  account: string;
  account_name?: string | null;
  label: string;
  expected_date: string;
  expected_amount: string;
  posted_date: string;
  posted_amount: string;
  variance: string;
  // #705: absent from cards drafted before it.
  schedule_id?: string | null;
  posted_description?: string | null;
  note?: string | null;
  amount_estimated?: boolean;
  amount_source?: string | null;
  reason?: string | null;
  // Decision 491: absent from a server before it.
  failed?: ("bank_text" | "amount" | "date")[] | null;
  price_changed?: boolean;
};
type AmountMatchOffer = components["schemas"]["AmountMatchOfferOut"];
type PriceChangeOffer = components["schemas"]["PriceChangeOfferOut"];
export type MatchOutcome = "accepted" | "rejected";

export function attentionMatchWords(
  difference: components["schemas"]["AttentionDifferenceOut"] | null | undefined,
  currency: string | undefined,
  fallback: string,
) {
  if (!difference) return fallback;
  const { direction, amount, percent, days } = difference;
  const money = direction === "same" ? "Same amount" :
    `${formatMoney(amount, { currency })} ${direction}${percent != null && percent >= 10 ? ` (${percent}%)` : ""}`;
  const when = days ? `${plural(Math.abs(days), "day")} ${days < 0 ? "early" : "late"}` : "on the day";
  return `${money} · ${when}`;
}

/** Days from one ISO date to another (calendar arithmetic on dates, never money). */
function daysBetween(from: string, to: string): number {
  const utc = (d: string) => Date.UTC(+d.slice(0, 4), +d.slice(5, 7) - 1, +d.slice(8, 10));
  return Math.round((utc(to) - utc(from)) / 86_400_000);
}

/** How far a match card's bank row is from what was scheduled, in words
 * (#705): "$583.20 less (55%) · 1 day early". `large` is a difference of a
 * quarter of the scheduled amount or more — the server's variance threshold —
 * which the card colours and the bulk confirm leaves to the person. */
export function matchDifference(
  draft: MatchDraft,
  currency?: string,
): { text: string; amount: string; when: string; large: boolean } {
  const more = sumMoney([absMoney(draft.posted_amount), negateMoney(absMoney(draft.expected_amount))]);
  const sign = moneySign(more);
  const percent = percentOf(more, draft.expected_amount);
  const large = percent !== null && percent >= 25;
  const amount =
    sign === 0
      ? "Same amount"
      : `${formatMoney(absMoney(more), { currency })} ${sign > 0 ? "more" : "less"}` +
        (percent !== null && percent >= 10 ? ` (${percent}%)` : "");
  const when = daysApart(draft);
  return { text: amount + (when && ` · ${when}`), amount, when, large };
}

/** "4 days early", "" on the day itself. */
function daysApart(draft: MatchDraft): string {
  const days = daysBetween(draft.expected_date, draft.posted_date);
  return days === 0 ? "" : `${Math.abs(days)} day${Math.abs(days) === 1 ? "" : "s"} ${days < 0 ? "early" : "late"}`;
}

/** The badges of a match card: each criterion the server says the bank
 * transaction does not meet (decision 491). By how much the amount differs is
 * the card's text to say; with nothing failed there is no badge for it. */
export function matchBadges(draft: MatchDraft, currency?: string): { text: string; warns: boolean }[] {
  const same = moneySign(draft.variance) === 0;
  if (draft.reason === "ambiguous") return [{ text: "Competing match", warns: true }];
  if (draft.failed?.length) {
    const words = {
      bank_text: "Check bank text",
      amount: draft.price_changed ? "Price changed" : "Amount differs",
      date: daysApart(draft),
    };
    return draft.failed.map((criterion) => ({ text: words[criterion], warns: true }));
  }
  if (!draft.failed && draft.reason === "payee") return [{ text: "Check bank text", warns: true }];
  if (!draft.failed && draft.reason === "price_changed") return [{ text: "Price changed", warns: true }];
  if (!same) return draft.failed ? [] : [{ text: "Amount differs", warns: matchDifference(draft, currency).large }];
  if (draft.reason === "recommend") return [{ text: "Amount and payee match", warns: false }];
  const asScheduled = draft.failed && draft.schedule_id && draft.posted_date === draft.expected_date;
  return [{ text: asScheduled ? "Matches the schedule" : "Same amount", warns: false }];
}

/** What a match card says under its name about the difference, leaving out
 * what a badge says already, and the amount where the sentence about the
 * difference has it (`said`). */
export function matchCompared(draft: MatchDraft, currency?: string, said = false): string {
  const badges = matchBadges(draft, currency);
  const { amount, when } = matchDifference(draft, currency);
  const agrees = moneySign(draft.variance) === 0 && badges.some((badge) => !badge.warns);
  return [agrees || said ? "" : amount, badges.some((badge) => badge.text === when) ? "" : when].filter(Boolean).join(" · ");
}

/** Why the matcher asked instead of confirming, said only when it changes
 * what to check (#705): an estimate or a difference speaks for itself. */
const REASON_TEXT: Record<string, string> = {
  ambiguous: "Another bank transaction looks just as likely.",
  payee: "The bank's text doesn't name it the same way.",
};

/** A certain match the household option holds for approval (#1047): said so,
 * and still confirmable in bulk, since nothing argues against it. */
const RECOMMEND_TEXT =
  "A certain match. Waiting for your approval because matching is set to Recommend.";

/** A bulk confirm takes only cards nothing argues against: no reason to look
 * closer and a difference under a quarter of the amount. */
export function confirmableInBulk(suggestion: SuggestionOut): boolean {
  if (suggestion.kind !== "match") return false;
  const draft = suggestion.draft as unknown as MatchDraft;
  const closer = ["ambiguous", "payee", "price_changed"].includes(draft.reason ?? "");
  return !closer && !matchDifference(draft).large;
}

/** After a confirm (#705): offer to confirm this schedule automatically from
 * now on, within the percentage its history fits, or at any amount. */
type OfferPromptProps<T> = {
  offer: T;
  label: string;
  resolution?: string | null;
  onResolved: (resolution: string | null) => void;
};

function AmountMatchPrompt({ offer, label, resolution, onResolved }: OfferPromptProps<AmountMatchOffer>) {
  const qc = useQueryClient();
  const save = useMutation({
    mutationFn: async (body: components["schemas"]["ScheduleUpdate"]) => {
      const { error } = await api.PATCH("/schedules/{schedule_id}", {
        params: { path: { schedule_id: offer.schedule_id } },
        body,
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: (_, body) => {
      qc.invalidateQueries({ queryKey: ["schedules"] });
      qc.invalidateQueries({ queryKey: ["suggestions"] });
      qc.invalidateQueries({ queryKey: ["auto-confirmed"] });
      onResolved(
        body.amount_match === "any"
          ? `${label} is now confirmed automatically at any amount.`
          : `${label} is now confirmed automatically within ${offer.suggested_percent}%.`,
      );
    },
  });
  if (resolution === null) return null;
  if (resolution !== undefined) return <p className="w-full text-xs text-muted-foreground">{resolution}</p>;
  return (
    <div className="flex w-full flex-wrap items-center gap-2 text-xs">
      <span>Confirm {label} automatically from now on?</span>
      {offer.suggested_percent != null && (
        <Button
          size="sm"
          variant="outline"
          disabled={save.isPending}
          onClick={() =>
            save.mutate({ amount_match: "within", within_percent: offer.suggested_percent })
          }
        >
          Within {offer.suggested_percent}%
        </Button>
      )}
      <Button
        size="sm"
        variant="outline"
        disabled={save.isPending}
        onClick={() => save.mutate({ amount_match: "any" })}
      >
        Any amount
      </Button>
      <Button size="sm" variant="ghost" onClick={() => onResolved(null)}>
        No thanks
      </Button>
      {save.error && <ErrorText>{save.error.message}</ErrorText>}
    </div>
  );
}

/** After a confirm whose bank amount differs from a fixed schedule's
 * (decision 197): offer to make it the schedule's amount from now on. */
function PriceChangePrompt({ offer, label, resolution, onResolved }: OfferPromptProps<PriceChangeOffer>) {
  const qc = useQueryClient();
  const save = useMutation({
    mutationFn: async () => {
      const { error } = await api.PATCH("/schedules/{schedule_id}", {
        params: { path: { schedule_id: offer.schedule_id } },
        body: { amount: offer.to_amount },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      for (const key of ["schedules", "suggestions"]) qc.invalidateQueries({ queryKey: [key] });
      onResolved(`${label} is now ${formatMoney(offer.to_amount)}.`);
    },
  });
  if (resolution === null) return null;
  if (resolution !== undefined) return <p className="w-full text-xs text-muted-foreground">{resolution}</p>;
  return (
    <div className="flex w-full flex-wrap items-center gap-2 text-xs">
      <span>
        Change {label} from {formatMoney(offer.from_amount)} to {formatMoney(offer.to_amount)}?
      </span>
      <Button size="sm" variant="outline" disabled={save.isPending} onClick={() => save.mutate()}>
        Update the schedule
      </Button>
      <Button size="sm" variant="ghost" onClick={() => onResolved(null)}>
        No thanks
      </Button>
      {save.error && <ErrorText>{save.error.message}</ErrorText>}
    </div>
  );
}


type SignChangeDraft = {
  account: string;
  account_id: string;
  feed_invert: boolean;
  count: number;
  skipped: number;
  imported: number;
  pairs: {
    date: string;
    was: string;
    now: string;
    original_id: string;
    outcome: string;
    /** The line was one you voided (#637): its copy is skipped too. */
    voided?: boolean;
  }[];
};

/** A bank that re-sent transactions with the opposite sign (#638, decision
 * 159): the mirrored pairs (what the bank sent before and now, its own
 * sign), what Purser did with them, what the person should do while sign
 * rules do not exist yet, and a link to the account's feed settings.
 * Acknowledge closes the episode; only a newly re-sent transaction opens
 * another. */
function SignChangeCard({
  suggestion,
  onDecided,
}: {
  suggestion: SuggestionOut;
  onDecided?: () => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const accountName = useAccountNames();
  const draft = suggestion.draft as unknown as SignChangeDraft;
  const [done, setDone] = useState(false);
  const { decide, error } = useDecide(suggestion.id, () => {
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    setDone(true);
    onDecided?.();
  });
  const name = accountName(draft.account);
  const rows = plural(draft.count, "transaction");
  const more = draft.count - draft.pairs.length;
  const details = <>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <span className="font-medium">The bank re-sent {rows} with the opposite sign</span>
        <span className="text-xs text-muted-foreground">{name}</span>
      </div>
      <p className="mt-1">
        Purser already had {draft.count === 1 ? "it" : "them"}. The bank may have changed how it
        signs amounts on this account, so new transactions there may be landing backwards.
        {draft.skipped > 0 && ` ${plural(draft.skipped, "copy", "copies")} skipped.`}
        {draft.imported > 0 &&
          ` ${plural(draft.imported, "copy", "copies")} of a pending transaction imported, as usual.`}
      </p>
      <Table className="mt-2">
        <thead>
          <tr>
            <Th>Date</Th>
            <Th>Bank sent before</Th>
            <Th>Bank sends now</Th>
          </tr>
        </thead>
        <tbody>
          {draft.pairs.map((pair, i) => (
            <tr key={`${pair.original_id}-${i}`}>
              <Td>{formatDate(pair.date)}</Td>
              <Td>{formatMoney(pair.was)}</Td>
              <Td>
                {formatMoney(pair.now)}
                {pair.voided && (
                  <span className="ml-2 text-xs text-muted-foreground">
                    (you voided this one; skipped)
                  </span>
                )}
              </Td>
            </tr>
          ))}
        </tbody>
      </Table>
      {more > 0 && <p className="mt-1 text-xs text-muted-foreground">and {more} more</p>}
      <p className="mt-2">
        <b>What to do:</b> check this account&apos;s new transactions. If the bank now sends every
        kind of transaction with the opposite sign, {draft.feed_invert ? "turn off" : "turn on"}{" "}
        &ldquo;The bank sends amounts with the opposite sign&rdquo; in the account&apos;s feed
        settings, then correct any new transaction that landed backwards.
      </p>
  </>;
  if (selection) {
    return <>
      <AttentionRow id={suggestion.id} name={name}
        why={`The bank re-sent ${rows} with the opposite sign`}
        result={done && <span role="status">Acknowledged.</span>}
        actions={!done && <>
          <Button size="sm" disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}>Acknowledge</Button>
          <Link to={`/accounts/${encodeURIComponent(draft.account_id)}?feed_settings=1`} className="text-sm underline">
            Open {name}&apos;s feed settings
          </Link>
        </>}
        details={details}
      />
      {error && <ErrorText>{error}</ErrorText>}
    </>;
  }
  return (
    <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
      {details}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        {!done && (
          <>
            <Button
              size="sm"
              disabled={decide.isPending}
              onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}
            >
              Acknowledge
            </Button>
            <Link
              to={`/accounts/${encodeURIComponent(draft.account_id)}?feed_settings=1`}
              className="text-sm underline"
            >
              Open {name}&apos;s feed settings
            </Link>
          </>
        )}
        {done && (
          <span role="status">
            Acknowledged. Purser tells you again only if the bank re-sends another transaction
            this way.
          </span>
        )}
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

/** A match card (#705, decision 86): is this bank transaction the scheduled
 * one? The two rows side by side with the bank's own description, the
 * difference in words, and why Purser asked when that matters. Confirm and
 * Not this one each leave an Undo; after Not this one the right row can be
 * picked. Nothing to edit, and no snooze: an open proposal already counts as
 * settled in the forecast. `outcome` is a decision made for the card from
 * outside it (the group's bulk confirm). */
export type MatchOffers = {
  bankText?: BankTextAnswer;
  amount?: AmountMatchOffer | null;
  price?: PriceChangeOffer | null;
};

function offersFromDecision(data: DecisionOut | undefined): MatchOffers {
  return { bankText: data?.match?.bank_text, amount: data?.amount_match_offer, price: data?.price_change_offer };
}

function MatchCard({
  suggestion,
  outcome: decidedOutside,
  matchOffers: offeredOutside,
  onDecided,
  onChosen,
}: {
  suggestion: SuggestionOut;
  outcome?: MatchOutcome;
  matchOffers?: MatchOffers;
  onDecided?: (outcome?: MatchOutcome, offers?: MatchOffers) => void;
  onChosen?: (chosen: boolean) => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const accountName = useAccountNames();
  const draft = suggestion.draft as unknown as MatchDraft;
  const accounts = useQuery(accountNamesQuery);
  const currency = accounts.data?.find((account) => account.path === draft.account)?.currency;
  const [outcome, setOutcome] = useState<MatchOutcome | "picked" | null>(decidedOutside ?? null);
  const [followUps, setFollowUps] = useState<MatchOffers>(offeredOutside ?? {});
  const [answers, setAnswers] = useState<Partial<Record<keyof MatchOffers, string | null>>>({});
  const answer = (kind: keyof MatchOffers, resolution: string | null) =>
    setAnswers((old) => ({ ...old, [kind]: resolution }));
  const [picking, setPicking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // What confirming records (#1836): one read answers every open proposal.
  const proposed = useQuery({
    queryKey: ["proposed-matches"],
    queryFn: async () => (await api.GET("/matching/proposed")).data ?? [],
    enabled: outcome === null,
  });
  const live = proposed.data?.find(
    (m) => m.expected_id === draft.expected_id && m.posted_id === draft.posted_id,
  );
  const shown = outcome === null ? live : undefined;
  const [choice, setChoice] = useDifferenceChoice(shown?.id ?? null);
  const { current } = useChoicePreview(shown?.id, choice);
  const chosen = choice.category !== "";
  useEffect(() => {
    if (!chosen) return;
    onChosen?.(true);
    return () => onChosen?.(false);
    // Told when a choice appears and when it goes, not at every render.
  }, [chosen]);
  useEffect(() => {
    if (!decidedOutside) return;
    setOutcome(decidedOutside);
    if (offeredOutside) {
      setFollowUps(offeredOutside);
      setAnswers({});
    }
  }, [decidedOutside, offeredOutside]);
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    qc.invalidateQueries({ queryKey: ["late-bills"] });
    qc.invalidateQueries({ queryKey: ["schedules"] });
    qc.invalidateQueries({ queryKey: ["needs-review"] });
    qc.invalidateQueries({ queryKey: ["proposed-matches"] });
    qc.invalidateQueries({ queryKey: ["register"] });
  };
  const decide = useMutation({
    mutationFn: async (decision: "accept" | "reject") => {
      const { data, error: err } = await api.POST("/suggestions/{suggestion_id}/decide", {
        params: { path: { suggestion_id: suggestion.id } },
        body: {
          decision,
          reject_scope: "exact",
          ...(decision === "accept" ? differenceBody(choice) : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
      return data as DecisionOut;
    },
    onSuccess: (data, decision) => {
      setError(null);
      const done: MatchOutcome = decision === "accept" ? "accepted" : "rejected";
      setOutcome(done);
      const offered = decision === "accept" ? offersFromDecision(data) : {};
      setFollowUps(offered);
      setAnswers({});
      refresh();
      onDecided?.(done, offered);
    },
    onError: (e: Error) => setError(e.message),
  });
  const undo = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/suggestions/{suggestion_id}/undo", {
        params: { path: { suggestion_id: suggestion.id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setError(null);
      setOutcome(null);
      setFollowUps({});
      setAnswers({});
      refresh();
    },
    onError: (e: Error) => setError(e.message),
  });
  const pick = useMutation({
    mutationFn: async (postedId: string) => {
      const { data, error: err } = await api.POST("/matching/match", {
        body: { expected_id: draft.expected_id, posted_id: postedId },
      });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: (data) => {
      setError(null);
      setPicking(false);
      setFollowUps({ bankText: data?.bank_text });
      setAnswers({});
      setOutcome("picked");
      refresh();
    },
    onError: (e: Error) => setError(e.message),
  });
  const difference = matchDifference(draft, currency);
  const said = shown?.difference_placement?.against === "scheduled";
  const compared = matchCompared(draft, currency, said);
  const reason =
    draft.reason === "recommend"
      ? RECOMMEND_TEXT
      : draft.reason === "payee"
        ? `Purser isn't sure this is ${draft.label}. ${REASON_TEXT.payee}`
        : draft.reason
          ? REASON_TEXT[draft.reason]
          : undefined;
  const busy = decide.isPending || undo.isPending || pick.isPending;

  const badges = matchBadges(draft, currency).map((badge) => (
    <Badge key={badge.text} variant={badge.warns ? "amber" : "default"}>{badge.text}</Badge>
  ));
  const comparison = <>
      {shown && (
        <div className="mt-3">
          <MatchDecision
            key={shown.id}
            match={shown}
            amount={draft.posted_amount}
            currency={currency}
            accountPath={draft.account}
            choice={choice}
            onChoice={setChoice}
            warns={difference.large}
            adjacentCategory={!!selection}
          />
        </div>
      )}
      <MatchEvidence rows={[
        {
          source: "Scheduled",
          date: draft.expected_date,
          description: draft.note ?? draft.label,
          amount: draft.amount_estimated ? <EstimatedAmount value={draft.expected_amount} source={draft.amount_source} currency={currency} /> : formatMoney(draft.expected_amount, { currency }),
        },
        {
          source: "Bank",
          date: draft.posted_date,
          description: draft.posted_description,
          amount: formatMoney(draft.posted_amount, { currency }),
        },
      ]} />
      {reason && <p className="mt-2 text-xs text-warning">{reason}</p>}
  </>;
  const canOfferBankText = outcome === "accepted" || outcome === "picked";
  const questionWaiting = Boolean(
    (canOfferBankText && followUps.bankText?.offer && answers.bankText === undefined) ||
    (outcome === "accepted" && (
      (followUps.price && answers.price === undefined) || (followUps.amount && answers.amount === undefined)
    )),
  );
  const offers = <>
    {canOfferBankText && <BankTextOffer answer={followUps.bankText} label={draft.label}
      resolution={answers.bankText} onResolved={(resolution) => answer("bankText", resolution)} />}
    {outcome === "accepted" && followUps.price && <PriceChangePrompt offer={followUps.price} label={draft.label}
      resolution={answers.price} onResolved={(resolution) => answer("price", resolution)} />}
    {outcome === "accepted" && followUps.amount && <AmountMatchPrompt offer={followUps.amount} label={draft.label}
      resolution={answers.amount} onResolved={(resolution) => answer("amount", resolution)} />}
  </>;
  const picker = <>
      {outcome === "rejected" && picking && (
        <div className="mt-2">
          <PaidPicker
            accountPath={draft.account}
            around={draft.expected_date}
            onPick={(postedId) => pick.mutate(postedId)}
            onCancel={() => setPicking(false)}
          />
        </div>
      )}
  </>;
  if (selection) {
    const result = outcome === "accepted" ? "Confirmed." : outcome === "rejected" ? "Not this one."
      : outcome === "picked" ? "Matched to the transaction you picked." : null;
    return <>
      <AttentionRow id={suggestion.id}
        name={<>{draft.label} <span className="inline-flex flex-wrap gap-1">{badges}</span></>}
        why={`${draft.account_name ?? accountName(draft.account)} · ${attentionMatchWords(suggestion.attention_difference, currency, difference.text)}`}
        date={draft.posted_date} negative={moneySign(draft.posted_amount) < 0} amount={formatMoney(draft.posted_amount, { currency })}
        result={result && <span role="status">{result}</span>}
        questionWaiting={questionWaiting}
        actions={<>
          {outcome === null && <>
            <Button size="sm" disabled={busy || !current} onClick={() => decide.mutate("accept")}>Confirm match</Button>
            <Button size="sm" variant="outline" disabled={busy} onClick={() => decide.mutate("reject")}>Not this one</Button>
          </>}
          {(outcome === "accepted" || outcome === "rejected") &&
            <Button size="sm" variant="outline" disabled={busy} onClick={() => undo.mutate()}>Undo</Button>}
          {outcome === "rejected" && !picking && (
            <Button size="sm" variant="outline" disabled={busy} onClick={() => { setPicking(true); selection.setOpen(suggestion.id); }}>
              Pick the right one
            </Button>
          )}
          <AttentionMore name={draft.label}>
            <MenuItem asChild><Link to={`/selection?id=${draft.expected_id}&id=${draft.posted_id}`}>Details</Link></MenuItem>
          </AttentionMore>
        </>}
        details={<>{comparison}{offers}{picker}</>}
      />
      {error && <ErrorText>{error}</ErrorText>}
    </>;
  }

  return (
    <article className="min-w-0 break-words rounded-lg border border-border bg-card p-3 text-sm sm:p-4">
      <header>
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h4 className="font-semibold">{draft.label}</h4>
          <span className="flex flex-wrap gap-1.5">
            {badges}
          </span>
        </div>
        <p className="mt-1 text-xs text-muted-foreground">
          <span>{draft.account_name ?? accountName(draft.account)}</span>
          {compared && (
            <>
              {" · "}
              <span className={difference.large && !said ? "text-warning" : undefined}>{compared}</span>
            </>
          )}
        </p>
      </header>
      {comparison}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        {outcome === null && (
          <>
            <Button size="sm" disabled={busy || !current} onClick={() => decide.mutate("accept")}>
              Confirm match
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => decide.mutate("reject")}>
              Not this one
            </Button>
          </>
        )}
        {outcome === "accepted" && (
          <>
            <span role="status">Confirmed.</span>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => undo.mutate()}>
              Undo
            </Button>
          </>
        )}
        {outcome === "rejected" && (
          <>
            <span role="status">Not this one.</span>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => undo.mutate()}>
              Undo
            </Button>
            {!picking && (
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => setPicking(true)}>
                Pick the right one
              </Button>
            )}
          </>
        )}
        {outcome === "picked" && <span role="status">Matched to the transaction you picked.</span>}
        <Link
          className="ml-auto text-xs underline"
          to={`/selection?id=${draft.expected_id}&id=${draft.posted_id}`}
        >
          Details
        </Link>
        {offers}
      </div>
      {picker}
      {error && <ErrorText>{error}</ErrorText>}
    </article>
  );
}

/** ", was 120.00" (or ", earlier 118.00 to 120.00") after a fixed draft,
 * which is the latest charge (#1189), when the charges before it differed. */
function earlierCharges(draft: Record<string, string | null>, summary: Summary): string {
  const earlier = summary.earlier_amount_range;
  if (draft.amount_type === "estimated" || !earlier || !draft.amount) return "";
  const latest = draft.amount;
  if (earlier.low === earlier.high)
    return compareMoney(earlier.low, latest) === 0 ? "" : `, was ${formatMoney(earlier.low)}`;
  return `, earlier ${formatMoney(earlier.low)} to ${formatMoney(earlier.high)}`;
}

function ScheduleCard({
  suggestion,
  onDecided,
}: {
  suggestion: SuggestionOut;
  onDecided?: () => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const [editing, setEditing] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const formId = useId();
  const accountName = useAccountNames();
  const draft = suggestion.draft as Record<string, string | null>;
  const tags = (suggestion.draft as { tags?: string[] | null }).tags ?? [];
  const accounts = useQuery(accountNamesQuery);
  const currency = accounts.data?.find((account) => account.path === draft.account)?.currency;
  // The category picker's value (#552, as on the schedule form): a category
  // path, or "[account path]" for a transfer — the draft's
  // counterparty_account. A schedule is one or the other, never both.
  const draftTarget = draft.counterparty_account
    ? `[${draft.counterparty_account}]`
    : (draft.category ?? "");
  const [edits, setEdits] = useState<Record<string, string>>({
    payee: draft.payee ?? "",
    memo: draft.memo ?? "",
    rrule: draft.rrule ?? "",
    dtstart: draft.dtstart ?? "",
    amount: draft.amount ?? "",
    target: draftTarget,
  });
  const { decide, error } = useDecide(suggestion.id, () => {
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    qc.invalidateQueries({ queryKey: ["schedules"] });
    onDecided?.();
  });

  const submitEdits = () => {
    const changed: Record<string, string | null> = {};
    const { target, ...fields } = edits;
    for (const [key, value] of Object.entries(fields)) {
      const before = draft[key] ?? "";
      if (value !== before) changed[key] = value === "" ? null : value;
    }
    if (target !== draftTarget) {
      const transfer = /^\[(.*)\]$/.exec(target);
      const category = transfer || target === "" ? null : target;
      const counterparty = transfer ? transfer[1] : null;
      if (category !== (draft.category ?? null)) changed.category = category;
      if (counterparty !== (draft.counterparty_account ?? null))
        changed.counterparty_account = counterparty;
    }
    // The draft's name is the derived label (#534): keep it in step with a
    // payee or memo edit, so accepting doesn't read the old name as a memo.
    if ("payee" in changed || "memo" in changed) {
      const label = (edits.memo || edits.payee || draft.name || "").trim();
      if (label) changed.name = label;
    }
    if (Object.keys(changed).length === 0) {
      decide.mutate({ decision: "accept", reject_scope: "exact" });
      return;
    }
    decide.mutate({ decision: "edit_then_accept", edits: changed, reject_scope: "exact" });
  };

  const editor = <>
      {editing && (
        <div className="mt-3 grid grid-cols-2 gap-2 md:grid-cols-3">
          {(["payee", "memo", "rrule", "dtstart", "amount", "target"] as const).map((key) => (
            <div key={key}>
              <Label className="text-xs" htmlFor={`${formId}-${key}`}>
                {
                  {
                    payee: "Payee",
                    memo: "Memo",
                    rrule: "Repeats",
                    dtstart: "First date",
                    amount: "Amount (negative for money out)",
                    target: "Category, or transfer to",
                  }[key]
                }
              </Label>
              {key === "rrule" ? (
                <RecurrenceInput
                  id={`${formId}-${key}`}
                  value={edits.rrule}
                  onChange={(value) => setEdits({ ...edits, rrule: value })}
                />
              ) : key === "target" ? (
                <CategorySelect
                  id={`${formId}-${key}`}
                  value={edits.target}
                  currentAccountPath={draft.account ?? ""}
                  direction={moneySign(edits.amount) > 0 ? "credit" : "debit"}
                  onChange={(value) => setEdits({ ...edits, target: value })}
                />
              ) : key === "payee" ? (
                <PayeeInput
                  id={`${formId}-${key}`}
                  account={draft.account ?? undefined}
                  value={edits.payee}
                  onChange={(value) => setEdits({ ...edits, payee: value })}
                />
              ) : (
                <Input
                  id={`${formId}-${key}`}
                  type={key === "dtstart" ? "date" : "text"}
                  value={edits[key]}
                  onChange={(e) => setEdits({ ...edits, [key]: e.target.value })}
                />
              )}
            </div>
          ))}
        </div>
      )}
  </>;
  const occurrenceSummary = suggestion.evidence_summary as Summary;
  const warnings = [
    occurrenceSummary.warning,
    occurrenceSummary.price_changed
      ? `Recent amount changed to ${formatMoney(occurrenceSummary.latest_amount, { currency })}. Verify the current price before creating a schedule.`
      : undefined,
  ].filter(Boolean);
  const name = draft.payee || draft.name || "Scheduled transaction";
  if (selection) {
    const result = decisionResult(decide);
    const facts = [
      suggestion.attention_cadence ?? (draft.rrule ? cadenceLabel(draft.rrule) : occurrenceSummary.cadence),
      accountName(draft.account),
      tags.length ? tagWords(tags) : null,
      occurrenceSummary.count ? `seen ${plural(occurrenceSummary.count, "time")}` : null,
      suggestion.source === "agent" ? "suggested by your agent" : null,
    ].filter(Boolean).join(" · ");
    const hasCharges = (suggestion.attention_charges?.length ?? occurrenceSummary.count ?? 0) > 0;
    const expanded = selection.open === suggestion.id;
    return <>
      <AttentionRow id={suggestion.id} name={name}
        why={<>
          {facts}
          {!expanded && warnings.map((warning) => <p key={warning} className="text-warning">{warning}</p>)}
        </>}
        date={suggestion.attention_next_date === undefined ? draft.dtstart : suggestion.attention_next_date} negative={moneySign(draft.amount) < 0} amount={draft.amount && (draft.amount_type === "estimated"
          ? <EstimatedAmount value={draft.amount} currency={currency} />
          : formatMoney(draft.amount, { currency }))}
        result={result && <span role="status">{decide.variables?.decision.includes("accept") ? "Scheduled transaction created." : result}</span>}
        actions={!result && (editing ? <>
          <Button size="sm" disabled={decide.isPending} onClick={submitEdits}>Create with edits</Button>
          <Button size="sm" variant="ghost" onClick={() => setEditing(false)}>Cancel</Button>
        </> : <>
          <Button size="sm" disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}>Create scheduled transaction</Button>
          <Button size="sm" variant="outline" onClick={() => {
            setEditing(true);
            selection.setOpen(suggestion.id);
          }}>Edit first…</Button>
          <SuggestionMore name={name} decide={decide} neverForPayee />
        </>)}
        details={hasCharges || warnings.length || occurrenceSummary.note || (editing && !result) ? <>
          {warnings.map((warning) => <p key={warning} className="text-warning">{warning}</p>)}
          {hasCharges && <ScheduleCharges suggestion={suggestion} account={accountName(draft.account)} currency={currency} />}
          {occurrenceSummary.note && <p>{occurrenceSummary.note}</p>}
          {!result && editor}
        </> : null}
      />
      {error && <ErrorText>{error}</ErrorText>}
    </>;
  }
  return (
    <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
      <CardHeader suggestion={suggestion} />
      <EvidenceLine suggestion={suggestion} noun="occurrences" />
      <p className="mt-2 text-xs text-muted-foreground">
        Creates an active scheduled transaction on {accountName(draft.account)}; no payment is
        sent. First date:{" "}
        {formatDate(edits.dtstart)}. Amount:{" "}
        {draft.amount_type === "estimated" && edits.amount ? (
          <EstimatedAmount value={edits.amount} />
        ) : (
          formatMoney(edits.amount)
        )}
        {edits.amount === draft.amount ? earlierCharges(draft, suggestion.evidence_summary as Summary) : ""}
        {tags.length ? `, ${tagWords(tags)}` : ""}. Pause or edit it from Bills &amp; income.
      </p>

      {editor}

      <div className="mt-3 flex flex-wrap gap-2">
        {!editing && !rejecting && (
          <>
            <Button
              size="sm"
              disabled={decide.isPending}
              onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}
            >
              Create scheduled transaction
            </Button>
            <Button size="sm" variant="outline" onClick={() => setEditing(true)}>
              Edit first
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={decide.isPending}
              onClick={() => decide.mutate({ decision: "snooze", reject_scope: "exact" })}
            >
              Snooze 30d
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setRejecting(true)}>
              Reject
            </Button>
          </>
        )}
        {editing && (
          <>
            <Button size="sm" disabled={decide.isPending} onClick={submitEdits}>
              Create with edits
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setEditing(false)}>
              Cancel
            </Button>
          </>
        )}
        {rejecting && (
          <RejectButtons
            pending={decide.isPending}
            neverLabel="Never for this payee"
            neverTitle="Never suggest this payee/counterparty on this account again"
            onReject={(scope) => decide.mutate({ decision: "reject", reject_scope: scope })}
            onCancel={() => setRejecting(false)}
          />
        )}
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

function ScheduleCharges({ suggestion, account, currency }: {
  suggestion: SuggestionOut; account: string; currency?: string;
}) {
  const detail = useQuery({
    queryKey: ["suggestion", suggestion.id],
    enabled: suggestion.attention_charges == null,
    queryFn: async () => {
      const { data, error } = await api.GET("/suggestions/{suggestion_id}", {
        params: { path: { suggestion_id: suggestion.id } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const legacy = detail.data?.evidence?.occurrences as Occurrence[] | undefined;
  const charges = suggestion.attention_charges ??
    legacy?.map((occurrence) => ({ ...occurrence, account })) ?? [];
  if (detail.error) return <ErrorText>{detail.error.message}</ErrorText>;
  if (detail.isLoading) return <p role="status">Loading evidence…</p>;
  if (!charges.length) return <p className="text-sm text-muted-foreground">No occurrence history attached.</p>;
  const total = (suggestion.evidence_summary as Summary).count ?? charges.length;
  return (
    <>
      {total > charges.length && <p className="text-xs text-muted-foreground">
        The latest {charges.length} of {total} occurrences
      </p>}
      <Table className="text-xs">
        <thead><tr><Th>Charged</Th><Th>Account</Th><Th className="text-right">Amount</Th></tr></thead>
        <tbody>{charges.map((charge, i) => (
          <tr key={`${charge.date}-${charge.transaction_id ?? i}`}>
            <Td className="whitespace-nowrap">{charge.transaction_id ? (
              <Link className="underline" to={`/selection?id=${charge.transaction_id}`}>{formatDate(charge.date)}</Link>
            ) : formatDate(charge.date)}</Td>
            <Td>{charge.account ?? account}</Td>
            <Td className="text-right tabular-nums">{formatMoney(charge.amount, { currency })}</Td>
          </tr>
        ))}</tbody>
      </Table>
    </>
  );
}

type SuggestionDecision = ReturnType<typeof useDecide>["decide"];

function decisionResult(decide: SuggestionDecision) {
  if (!decide.isSuccess) return null;
  switch (decide.variables.decision) {
    case "snooze": return "Snoozed.";
    case "reject": return decide.variables.reject_scope === "exact" ? "Rejected." : "Hidden.";
    default: return "Accepted.";
  }
}

function SuggestionMore({ name, decide, neverForPayee, onReject }: {
  name: string;
  decide: SuggestionDecision;
  neverForPayee?: boolean;
  onReject?: () => void;
}) {
  const explanationId = useId();
  return (
    <AttentionMore name={name}>
      <MenuItem disabled={decide.isPending} onSelect={() => decide.mutate({ decision: "snooze", reject_scope: "exact" })}>
        Snooze 30d
      </MenuItem>
      {onReject && <MenuItem disabled={decide.isPending} onSelect={onReject}>Reject</MenuItem>}
      {neverForPayee && <>
        <MenuSeparator />
        <MenuItem disabled={decide.isPending} onSelect={() => decide.mutate({ decision: "reject", reject_scope: "exact" })}>
          Reject this one
        </MenuItem>
        <MenuItem aria-label="Never for this payee" aria-describedby={explanationId}
          className="max-w-60 flex-col items-start gap-0"
          disabled={decide.isPending} onSelect={() => decide.mutate({ decision: "reject", reject_scope: "counterparty" })}>
          Never for this payee
          <span id={explanationId} className="text-xs text-muted-foreground">
            Also suppresses future patterns for this account and payee.
          </span>
        </MenuItem>
      </>}
    </AttentionMore>
  );
}

type TradeRuleDraft = {
  account: string;
  account_id: string;
  match_field: "payee" | "description" | "payee_or_description";
  match_mode: "equals" | "prefix" | "contains";
  match_text: string;
  direction: "debit" | "credit" | null;
};

const MATCH_FIELD_LABEL: Record<TradeRuleDraft["match_field"], string> = {
  payee: "payee",
  description: "bank text",
  payee_or_description: "payee or bank text",
};
const MATCH_MODE_LABEL: Record<TradeRuleDraft["match_mode"], string> = {
  equals: "is",
  prefix: "starts with",
  contains: "contains",
};

/** A trade_rule suggestion (#591, decision 119): you marked a row on a
 * brokerage account as a securities trade, and Purser offers a rule that
 * marks rows like it the same way. Purser never decides which rows are
 * trades by itself (brokers word them differently), so the wording is
 * yours to edit. Accept creates the rule as a draft; activating it is the
 * next step, and history is marked only through the REST API's
 * apply-history (a dry run first); the Purser UI has no control for it. */
function TradeRuleCard({
  suggestion,
  onDecided,
}: {
  suggestion: SuggestionOut;
  onDecided?: () => void;
}) {
  const qc = useQueryClient();
  const selection = useContext(AttentionRows);
  const accountName = useAccountNames();
  const draft = suggestion.draft as unknown as TradeRuleDraft;
  const [editing, setEditing] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [edits, setEdits] = useState({
    match_field: draft.match_field,
    match_mode: draft.match_mode,
    match_text: draft.match_text,
    direction: draft.direction ?? "",
  });
  const [created, setCreated] = useState<{ id: string; projected: number } | null>(null);
  const [finished, setFinished] = useState<string | null>(null);
  const [activationError, setActivationError] = useState<string | null>(null);

  const finish = () => {
    qc.invalidateQueries({ queryKey: ["suggestions"] });
    qc.invalidateQueries({ queryKey: ["rules"] });
    onDecided?.();
  };
  const { decide, error } = useDecide(suggestion.id, (data) => {
    if (data.rule) {
      qc.invalidateQueries({ queryKey: ["rules"] });
      setCreated({ id: data.rule.id, projected: data.projected_matches ?? 0 });
      if (selection) onDecided?.();
      return;
    }
    finish();
  });
  const activate = useMutation({
    mutationFn: async (ruleId: string) => {
      const { error: err } = await api.POST("/rules/{rule_id}/state", {
        params: { path: { rule_id: ruleId } },
        body: { state: "active" },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setFinished("Rule activated.");
      finish();
    },
    onError: (e: Error) => setActivationError(e.message),
  });

  const submitEdits = () => {
    const changed: Record<string, string | null> = {};
    if (edits.match_field !== draft.match_field) changed.match_field = edits.match_field;
    if (edits.match_mode !== draft.match_mode) changed.match_mode = edits.match_mode;
    if (edits.match_text.trim() !== draft.match_text) changed.match_text = edits.match_text.trim();
    if (edits.direction !== (draft.direction ?? ""))
      changed.direction = edits.direction === "" ? null : edits.direction;
    if (Object.keys(changed).length === 0) {
      decide.mutate({ decision: "accept", reject_scope: "exact" });
      return;
    }
    decide.mutate({ decision: "edit_then_accept", edits: changed, reject_scope: "exact" });
  };

  const direction =
    draft.direction === "debit"
      ? "money out (buys)"
      : draft.direction === "credit"
        ? "money in (sells)"
        : "either direction";

  if (created && !selection) {
    return (
      <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
        <CardHeader suggestion={suggestion} />
        <p className="mt-2">
          Rule created as a <strong>draft</strong>. It matches <strong>{created.projected}</strong>{" "}
          row(s) in your history today. Active, it marks new rows like these as a securities trade
          as they arrive. Past rows are marked only by applying the rule to history through the
          REST API (<code>POST /rules/{"{rule_id}"}/apply-history</code>, a dry run first).
        </p>
        <div className="mt-3 flex flex-wrap gap-2">
          <Button size="sm" disabled={activate.isPending} onClick={() => activate.mutate(created.id)}>
            Activate
          </Button>
          <Button size="sm" variant="ghost" onClick={finish}>
            Leave as draft
          </Button>
          <Link to="/settings/rules" className="self-center text-xs underline">
            review on the Rules page
          </Link>
        </div>
        {activationError && <ErrorText>{activationError}</ErrorText>}
      </div>
    );
  }

  const editor = <>
      {editing && (
        <div className="mt-3 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div>
            <Label className="text-xs" htmlFor={`${suggestion.id}-field`}>
              Match on
            </Label>
            <select
              id={`${suggestion.id}-field`}
              className="h-9 w-full rounded-md border border-border bg-card px-2 text-sm"
              value={edits.match_field}
              onChange={(e) =>
                setEdits({ ...edits, match_field: e.target.value as TradeRuleDraft["match_field"] })
              }
            >
              <option value="payee_or_description">payee or bank text</option>
              <option value="payee">payee</option>
              <option value="description">bank text</option>
            </select>
          </div>
          <div>
            <Label className="text-xs" htmlFor={`${suggestion.id}-mode`}>
              How
            </Label>
            <select
              id={`${suggestion.id}-mode`}
              className="h-9 w-full rounded-md border border-border bg-card px-2 text-sm"
              value={edits.match_mode}
              onChange={(e) =>
                setEdits({ ...edits, match_mode: e.target.value as TradeRuleDraft["match_mode"] })
              }
            >
              <option value="prefix">starts with</option>
              <option value="contains">contains</option>
              <option value="equals">is</option>
            </select>
          </div>
          <div>
            <Label className="text-xs" htmlFor={`${suggestion.id}-text`}>
              Text
            </Label>
            <Input
              id={`${suggestion.id}-text`}
              value={edits.match_text}
              onChange={(e) => setEdits({ ...edits, match_text: e.target.value })}
            />
          </div>
          <div>
            <Label className="text-xs" htmlFor={`${suggestion.id}-direction`}>
              Direction
            </Label>
            <select
              id={`${suggestion.id}-direction`}
              className="h-9 w-full rounded-md border border-border bg-card px-2 text-sm"
              value={edits.direction}
              onChange={(e) => setEdits({ ...edits, direction: e.target.value })}
            >
              <option value="debit">money out (buys)</option>
              <option value="credit">money in (sells)</option>
              <option value="">either</option>
            </select>
          </div>
        </div>
      )}

  </>;
  const rejectChoices = (
    <RejectButtons
      pending={decide.isPending}
      neverLabel="Never for this account"
      neverTitle="Never suggest a securities-trade rule for this account again"
      accountOnly
      onReject={(scope) => decide.mutate({ decision: "reject", reject_scope: scope })}
      onCancel={() => setRejecting(false)}
    />
  );
  if (selection) {
    const name = accountName(draft.account);
    const why = `Mark ${MATCH_FIELD_LABEL[draft.match_field]} ${MATCH_MODE_LABEL[draft.match_mode]} “${draft.match_text}” as securities trades`;
    const result = finished ?? (created ? "Draft rule created." : decisionResult(decide));
    return <>
      <AttentionRow id={suggestion.id} name={name} why={why}
        result={result && <span role="status">{result}</span>}
        questionWaiting={Boolean(created && !finished)}
        actions={!result && (editing ? <>
          <Button size="sm" disabled={decide.isPending || !edits.match_text.trim()} onClick={submitEdits}>Create with edits</Button>
          <Button size="sm" variant="ghost" onClick={() => setEditing(false)}>Cancel</Button>
        </> : <>
          <Button size="sm" disabled={decide.isPending}
            onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}>Create draft rule</Button>
          <Button size="sm" variant="outline" onClick={() => {
            setRejecting(false);
            setEditing(true);
            selection.setOpen(suggestion.id);
          }}>Edit & accept</Button>
          <SuggestionMore name={name} decide={decide} onReject={() => {
            setEditing(false);
            setRejecting(true);
            selection.setOpen(suggestion.id);
          }} />
        </>)}
        details={<>
          <p>{direction} → Securities trade</p>
          <RuleCountLine count={created?.projected ?? (suggestion.evidence_summary as Summary).projected_matches}
            verb="mark" noun="row" />
          {!created && <EvidenceLine suggestion={suggestion} noun="marked row(s)" />}
          {created && !finished && <>
            <p>Activate this rule to mark new bank transactions as securities trades?</p>
            <div className="flex flex-wrap gap-2">
              <Button size="sm" disabled={activate.isPending} onClick={() => activate.mutate(created.id)}>Activate</Button>
              <Button size="sm" variant="outline" onClick={() => { setFinished("Left as draft."); finish(); }}>Leave as draft</Button>
              <AttentionMore name={name}>
                <MenuItem asChild><Link to="/settings/rules">Review on the Rules page</Link></MenuItem>
              </AttentionMore>
            </div>
          </>}
          {!result && editor}
          {rejecting && !result && <div className="flex flex-wrap gap-2">{rejectChoices}</div>}
        </>}
      />
      {(activationError || error) && <ErrorText>{activationError || error}</ErrorText>}
    </>;
  }
  return (
    <div className="min-w-0 break-words rounded-lg border border-border p-3 text-sm">
      <CardHeader suggestion={suggestion} />
      <p className="mt-1 text-xs">
        On {accountName(draft.account)}: {MATCH_FIELD_LABEL[draft.match_field]}{" "}
        {MATCH_MODE_LABEL[draft.match_mode]} <span className="font-medium">"{draft.match_text}"</span>{" "}
        · {direction} → Securities trade
      </p>
      <RuleCountLine
        count={(suggestion.evidence_summary as Summary).projected_matches}
        verb="mark"
        noun="row"
      />
      <EvidenceLine suggestion={suggestion} noun="marked row(s)" />

      {editor}
      <div className="mt-3 flex flex-wrap gap-2">
        {!editing && !rejecting && (
          <>
            <Hint text="Creates the rule as a draft; activating it is the next step">
              <Button
                size="sm"
                disabled={decide.isPending}
                onClick={() => decide.mutate({ decision: "accept", reject_scope: "exact" })}
              >
                Create draft rule
              </Button>
            </Hint>
            <Button size="sm" variant="outline" onClick={() => setEditing(true)}>
              Edit & accept
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={decide.isPending}
              onClick={() => decide.mutate({ decision: "snooze", reject_scope: "exact" })}
            >
              Snooze 30d
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setRejecting(true)}>
              Reject
            </Button>
          </>
        )}
        {editing && (
          <>
            <Button
              size="sm"
              disabled={decide.isPending || !edits.match_text.trim()}
              onClick={submitEdits}
            >
              Create with edits
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setEditing(false)}>
              Cancel
            </Button>
          </>
        )}
        {rejecting && rejectChoices}
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

function RecurrenceInput({
  id,
  value,
  onChange,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
}) {
  const monthly = /^FREQ=MONTHLY;BYMONTHDAY=(\d{1,2})$/.exec(value);
  const weekly = /^FREQ=WEEKLY;(?:INTERVAL=(2|4);)?BYDAY=(MO|TU|WE|TH|FR|SA|SU)$/.exec(value);
  const mode = monthly ? "monthly" : weekly ? `weeks-${weekly[1] || "1"}` : "custom";
  const [custom, setCustom] = useState(mode === "custom");
  return (
    <div className="space-y-2">
      <select
        id={id}
        className="h-9 w-full rounded-md border border-border bg-card px-2 text-sm"
        value={custom ? "custom" : mode}
        onChange={(e) => {
          const next = e.target.value;
          setCustom(next === "custom");
          if (next === "monthly") onChange(`FREQ=MONTHLY;BYMONTHDAY=${monthly?.[1] || "1"}`);
          else if (next !== "custom")
            onChange(
              `FREQ=WEEKLY;${next === "weeks-1" ? "" : `INTERVAL=${next.slice(-1)};`}BYDAY=${weekly?.[2] || "MO"}`,
            );
        }}
      >
        <option value="monthly">Every month</option>
        <option value="weeks-1">Every week</option>
        <option value="weeks-2">Every 2 weeks</option>
        <option value="weeks-4">Every 4 weeks</option>
        <option value="custom">Custom recurrence</option>
      </select>
      {custom ? (
        <Input
          aria-label="Custom recurrence rule"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      ) : monthly ? (
        <Input
          type="number"
          aria-label="Day of month"
          min={1}
          max={31}
          value={monthly[1]}
          onChange={(e) => onChange(`FREQ=MONTHLY;BYMONTHDAY=${e.target.value}`)}
        />
      ) : (
        <select
          className="h-9 w-full rounded-md border border-border bg-card px-2 text-sm"
          aria-label="Day of week"
          value={weekly?.[2] || "MO"}
          onChange={(e) => onChange(value.replace(/BYDAY=\w+/, `BYDAY=${e.target.value}`))}
        >
          {["MO", "TU", "WE", "TH", "FR", "SA", "SU"].map((day, i) => (
            <option key={day} value={day}>
              {["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][i]}
            </option>
          ))}
        </select>
      )}
    </div>
  );
}
