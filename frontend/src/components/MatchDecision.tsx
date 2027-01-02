/* A proposed match with its controls (#1836, decision 493): where the
 * difference goes, first; the line that takes it; the unchanged lines behind
 * their count; and Change, which puts this one match's difference in another
 * category. The server answers every placement (`GET /matching/{id}/preview`),
 * so nothing is worked out here. Needs attention shows it on the card, the
 * register in the row's panel. */

import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { moneySign } from "../lib/money";
import { usePathNames } from "../lib/names";
import CategorySelect from "./CategorySelect";
import { MatchEffect, MatchLines, type PreviewedMatch } from "./Recommended";
import { Button, ErrorText, Label } from "./ui";

type MatchOut = components["schemas"]["MatchOut"];

/** What confirming sends about the difference: nothing while the person
 * changed nothing. */
export type DifferenceBody = { difference_category?: string; keep_for_schedule?: boolean };

export type DifferenceChoice = {
  /** "" while the schedule's own rule decides. */
  category: string;
  keep: boolean;
};

export const NO_CHOICE: DifferenceChoice = { category: "", keep: false };

/** The choice for the match shown now, null while none is: a choice that is
 * no longer drawn (another panel, another match, a decided card) is gone. */
export function useDifferenceChoice(
  shownFor: string | null,
): [DifferenceChoice, (choice: DifferenceChoice) => void] {
  const [state, setState] = useState({ shownFor, choice: NO_CHOICE });
  if (state.shownFor !== shownFor) setState({ shownFor, choice: NO_CHOICE });
  return [
    state.shownFor === shownFor ? state.choice : NO_CHOICE,
    (choice) => setState({ shownFor, choice }),
  ];
}

export function differenceBody(choice: DifferenceChoice): DifferenceBody {
  if (!choice.category) return {};
  return { difference_category: choice.category, ...(choice.keep ? { keep_for_schedule: true } : {}) };
}

/** What the server says a match records with the category chosen. `current`
 * says whether the figures drawn are the ones confirming would record: not
 * while a newly chosen category is read, nor when it is refused. The card and
 * its Confirm button read the same query. */
export function useChoicePreview(matchId: string | undefined, choice: DifferenceChoice) {
  const chosen = !!matchId && choice.category !== "";
  const preview = useQuery({
    // Under the proposals' key: what refreshes them reads this again.
    queryKey: ["proposed-matches", "preview", matchId, choice.category],
    enabled: chosen,
    queryFn: async () => {
      const { data, error } = await api.GET("/matching/{match_id}/preview", {
        params: { path: { match_id: matchId ?? "" }, query: { difference_category: choice.category } },
      });
      if (error) throw new Error(errorDetail(error));
      return data as MatchOut;
    },
  });
  return {
    match: chosen ? preview.data : undefined,
    current: !chosen || (!!preview.data && !preview.isError),
    error: chosen && preview.isError ? preview.error.message : null,
  };
}

export function MatchDecision({
  match,
  amount,
  currency,
  accountPath,
  choice,
  onChoice,
  warns,
  adjacentCategory,
}: {
  match: PreviewedMatch & Pick<MatchOut, "id">;
  /** The bank row's. */
  amount: string;
  currency?: string | null;
  accountPath: string;
  choice: DifferenceChoice;
  onChoice: (choice: DifferenceChoice) => void;
  warns?: boolean;
  adjacentCategory?: boolean;
}) {
  const id = useId();
  const pathName = usePathNames();
  const [open, setOpen] = useState(false);
  const [changing, setChanging] = useState(false);
  const preview = useChoicePreview(match.id, choice);
  const shown: PreviewedMatch = preview.match ?? match;
  const placement = match.difference_placement;
  return (
    <div className="flex max-w-lg flex-col gap-2" role="group" aria-label="What the match records">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1" aria-live="polite">
        {preview.current && <MatchEffect match={shown} currency={currency} pathName={pathName} warns={warns} />}
        {placement?.can_change && !changing && (
          <Button type="button" size="sm" variant="outline" onClick={() => setChanging(true)}>
            Change
          </Button>
        )}
      </div>
      {changing && (
        <div className="flex flex-col gap-2 rounded-md border border-border p-2">
          <Label htmlFor={`${id}-category`}>Category for the difference</Label>
          <div className="flex flex-wrap items-center gap-2">
            <div className="min-w-0 flex-1">
              <CategorySelect
                id={`${id}-category`}
                aria-label="Category for the difference"
                value={choice.category}
                currentAccountPath={accountPath}
                transfers={false}
                direction={moneySign(amount) > 0 ? "credit" : "debit"}
                onChange={(category) => onChoice({ ...choice, category })}
              />
            </div>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => {
                setChanging(false);
                onChoice(NO_CHOICE);
              }}
            >
              Cancel
            </Button>
          </div>
          {placement?.can_keep && (
            <label className="flex items-center gap-1.5 text-xs">
              <input
                type="checkbox"
                checked={choice.keep}
                disabled={!choice.category}
                onChange={(e) => onChoice({ ...choice, keep: e.target.checked })}
              />
              Use this category from now on
            </label>
          )}
          {preview.error && <ErrorText>{preview.error}</ErrorText>}
        </div>
      )}
      {preview.current && (
        <MatchLines
          match={shown}
          amount={amount}
          currency={currency}
          pathName={pathName}
          open={open}
          adjacentCategory={adjacentCategory}
          onToggle={() => setOpen(!open)}
        />
      )}
    </div>
  );
}
