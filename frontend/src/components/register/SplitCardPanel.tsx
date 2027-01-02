/* A waiting "Split like last time?" card opened on its row (#1080): the
 * same card the suggestions inbox shows (accept, edit, snooze, reject),
 * loaded when the row's badge opens it. */

import { useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { QueryState } from "../QueryState";
import { SuggestionCard, type SuggestionOut } from "../SuggestionCard";

export function SplitCardPanel({ cardId, onDecided }: { cardId: string; onDecided: () => void }) {
  const card = useQuery({
    queryKey: ["suggestion", cardId],
    queryFn: async () => {
      const { data, error } = await api.GET("/suggestions/{suggestion_id}", {
        params: { path: { suggestion_id: cardId } },
      });
      if (error) throw new Error(errorDetail(error));
      return data as SuggestionOut;
    },
  });
  return (
    <QueryState query={card} what="the split suggestion">
      {(suggestion) => <SuggestionCard suggestion={suggestion} onDecided={onDecided} />}
    </QueryState>
  );
}
