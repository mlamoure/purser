/** After a match a person made or confirmed whose bank text the schedule
 * does not look for (#1622, decision 453): offer to look for it next time.
 * The answer to the match names a text to start from (`bank_text.offer`), the
 * bank's first words without a digit. It can be words every payment has ("ACH
 * DEBIT"), so the person can change it before it joins the schedule's list. */

import { useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { Button, ErrorText, Input, Label } from "./ui";

/** What a match's answer says about the bank's text; null when no schedule
 * made the entry. */
export type BankTextAnswer = components["schemas"]["MatchBankTextOut"] | null | undefined;

export default function BankTextOffer({ answer, label, resolution, onResolved }: {
  answer: BankTextAnswer;
  label: string;
  /** Undefined until answered, null if declined, or the bank text that was saved. */
  resolution?: string | null;
  onResolved?: (resolution: string | null) => void;
}) {
  const qc = useQueryClient();
  const id = useId();
  const [localResolution, setLocalResolution] = useState<string | null>();
  const resolved = onResolved ? resolution : localResolution;
  const resolve = onResolved ?? setLocalResolution;
  // What the person typed; null while the offer stands as it came.
  const [typed, setTyped] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: async ({ schedule_id, text }: { schedule_id: string; text: string }) => {
      const { error } = await api.PATCH("/schedules/{schedule_id}", {
        params: { path: { schedule_id } },
        body: { add_payee_match_text: text },
      });
      if (error) throw new Error(errorDetail(error));
    },
    // The schedule's waiting matches are decided again with the new text.
    onSuccess: (_, { text }) => {
      resolve(text);
      void qc.invalidateQueries();
    },
  });
  if (!answer?.offer || resolved === null) return null;
  if (resolved !== undefined)
    return (
      <p role="status" className="w-full break-words text-xs text-muted-foreground">
        {label} now also matches the bank text{" "}
        <span className="font-medium text-foreground">{resolved}</span>.
      </p>
    );
  const text = typed ?? answer.offer;
  return (
    <form
      className="w-full text-xs"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate({ schedule_id: answer.schedule_id, text: text.trim() });
      }}
    >
      <Label htmlFor={id} className="text-xs">
        Also match this bank text next time
      </Label>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <Input
          id={id}
          className="h-8 min-w-0 flex-1 basis-40 text-xs sm:max-w-72"
          maxLength={200}
          value={text}
          onChange={(e) => setTyped(e.target.value)}
        />
        <Button type="submit" size="sm" variant="outline" disabled={save.isPending || text.trim() === ""}>
          Add
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={() => resolve(null)}>
          No thanks
        </Button>
      </div>
      {save.error && <ErrorText>{save.error.message}</ErrorText>}
    </form>
  );
}
