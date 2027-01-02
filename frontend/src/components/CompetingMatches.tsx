import { AttentionRow, AttentionRows } from "./AttentionRow";
import { useContext, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { ATTENTION_KEY } from "../lib/attention";
import { formatMoney } from "../lib/money";
import { accountNamesQuery, useAccountNames } from "../lib/names";
import BankTextOffer, { type BankTextAnswer } from "./BankTextOffer";
import { EstimatedAmount } from "./EstimatedAmount";
import MatchEvidence, { comparisonDate } from "./MatchEvidence";
import { matchDifference, type MatchDraft } from "./SuggestionCard";
import { Badge, Button, ErrorText } from "./ui";

export type MatchChoice = {
  suggestionId: string;
  matchId: string;
  draft: MatchDraft;
};

export type MatchChoices = [MatchChoice, MatchChoice];

const pair = <T,>(rows: [T, T], reversed: boolean): [T, T] =>
  reversed ? [rows[1], rows[0]] : rows;

export default function CompetingMatches({
  choices,
  rowId,
  individualCards,
  onConfirmed,
  onUndone,
}: {
  choices: MatchChoices;
  rowId?: string;
  individualCards: ReactNode;
  onConfirmed: () => void;
  onUndone: () => void;
}) {
  const qc = useQueryClient();
  const open = useContext(AttentionRows);
  const accountName = useAccountNames();
  const [selected, setSelected] = useState<[string, string]>(["", ""]);
  const [showIndividual, setShowIndividual] = useState(false);
  const [accepted, setAccepted] = useState<{ id: string; expected_id: string; bank_text?: BankTextAnswer }[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [bankTextResolutions, setBankTextResolutions] = useState<Partial<Record<string, string | null>>>({});
  const drafts = choices.map((choice) => choice.draft);
  const [first, second] = drafts;
  const accounts = useQuery(accountNamesQuery);
  const currency = accounts.data?.find((account) => account.path === first.account)?.currency;
  const label = (d: MatchDraft) => d.note ? `${d.label} · ${d.note}` : d.label;
  const name = (d: MatchDraft) => first.label === second.label && d.note ? d.note : label(d);
  const heading = first.label === second.label
    ? `${first.label} · ${name(first)} & ${name(second)}`
    : `${name(first)} & ${name(second)}`;
  const swapped = selected[0] === second.posted_id;
  const ready = selected.every((id) => drafts.some((d) => d.posted_id === id)) && selected[0] !== selected[1];
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ATTENTION_KEY });
    for (const key of ["suggestions", "late-bills", "schedules", "needs-review", "register", "proposed-matches"])
      void qc.invalidateQueries({ queryKey: [key] });
  };
  const confirm = useMutation({
    mutationFn: async () => {
      const { data, error } = await api.POST("/matching/confirm-proposals", {
        body: {
          suggestion_ids: choices.map((c) => c.suggestionId),
          match_ids: choices.map((c) => c.matchId),
          swapped,
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    onSuccess: (matches) => {
      setAccepted(matches);
      setBankTextResolutions({});
      setError(null);
      onConfirmed();
      refresh();
    },
    onError: (err) => setError(err.message),
  });
  const undo = useMutation({
    mutationFn: async (ids: string[]) => {
      const { error } = await api.POST("/matching/undo-proposals", { body: { match_ids: ids } });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      setAccepted(null);
      setError(null);
      setSelected(["", ""]);
      onUndone();
      refresh();
    },
    onError: (err) => setError(err.message),
  });
  const busy = confirm.isPending || undo.isPending;

  const comparison = (
    <>
      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        {drafts.map((d, i) => (
          <label className="min-w-0 space-y-1 text-xs font-medium" key={d.expected_id}>
            Bank transaction for {name(d)}
            <select
              className="block w-full rounded-md border border-border bg-background px-2 py-2 text-sm"
              value={selected[i]}
              disabled={busy}
              onChange={(e) => setSelected(pair([e.target.value, selected[1 - i]], i === 1))}
            >
              <option value="">Choose a bank transaction…</option>
              {drafts.map((bank) => (
                <option key={bank.posted_id} value={bank.posted_id} disabled={bank.posted_id === selected[1 - i]}>
                  {comparisonDate(bank.posted_date)} · {bank.posted_description || "Bank"} · {formatMoney(bank.posted_amount, { currency })}
                </option>
              ))}
            </select>
          </label>
        ))}
      </div>
      <div aria-live="polite" className="mt-2 space-y-1 text-xs">
        {drafts.map((d, i) => {
          const bank = drafts.find((row) => row.posted_id === selected[i]);
          if (!bank) return null;
          const difference = matchDifference({ ...d, posted_date: bank.posted_date, posted_amount: bank.posted_amount }, currency);
          return <p key={d.expected_id} className={difference.large ? "text-warning" : undefined}>{name(d)} · {difference.text}</p>;
        })}
      </div>
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <Button type="button" size="sm" disabled={!ready || busy} onClick={() => confirm.mutate()}>
          Confirm both
        </Button>
        <Link
          className="text-xs underline"
          to={`/selection?${new URLSearchParams(drafts.flatMap((d) => [["id", d.expected_id], ["id", d.posted_id]]))}`}
        >
          Inspect all four transactions
        </Link>
      </div>
    </>
  );

  const card = (
    <article className="min-w-0 break-words rounded-lg border border-border bg-card p-3 text-sm sm:p-4">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="font-semibold">{heading}</h4>
        {!accepted && <Badge variant="amber">2 possible pairings</Badge>}
      </header>
      {accepted ? (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <span role="status">Both matches confirmed.</span>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={busy}
            onClick={() => undo.mutate(accepted.map((m) => m.id))}
          >
            Undo
          </Button>
          {drafts.map((d) => (
            <BankTextOffer
              key={d.expected_id}
              answer={accepted.find((m) => m.expected_id === d.expected_id)?.bank_text}
              label={label(d)}
              resolution={bankTextResolutions[d.expected_id]}
              onResolved={(resolution) => setBankTextResolutions((old) => ({ ...old, [d.expected_id]: resolution }))}
            />
          ))}
        </div>
      ) : (
        <>
          <p className="mt-1 text-xs text-muted-foreground">
            {first.account_name ?? accountName(first.account)} · Two bank transactions could fit these entries.
          </p>
          <MatchEvidence rows={drafts.map((d) => ({
            source: "Scheduled",
            date: d.expected_date,
            description: name(d),
            amount: d.amount_estimated ? <EstimatedAmount value={d.expected_amount} source={d.amount_source} currency={currency} /> : formatMoney(d.expected_amount, { currency }),
          }))} />
          {rowId ? comparison : (
            <details className="mt-3">
              <summary className="cursor-pointer font-medium">Compare bank transactions</summary>
              {comparison}
            </details>
          )}
          <details className="mt-2" onToggle={(e) => setShowIndividual(e.currentTarget.open)}>
            <summary className="cursor-pointer text-xs underline">Review matches individually</summary>
            {showIndividual && <AttentionRows.Provider value={null}><div className="mt-2 space-y-2">{individualCards}</div></AttentionRows.Provider>}
          </details>
        </>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </article>
  );
  if (!rowId) return card;
  return (
    <AttentionRow id={rowId} name={heading}
      why={`${first.account_name ?? accountName(first.account)} · 2 possible pairings`}
      date={first.posted_date}
      amount={formatMoney(first.posted_amount, { currency })}
      result={accepted && <span role="status">Both matches confirmed.</span>}
      questionWaiting={accepted?.some((match) => match.bank_text?.offer && bankTextResolutions[match.expected_id] === undefined)}
      actions={accepted
        ? <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => undo.mutate(accepted.map((m) => m.id))}>Undo</Button>
        : <Button type="button" size="sm" variant="outline" onClick={() => open?.setOpen(rowId)}>Compare bank transactions</Button>}
      details={card}
    />
  );
}
