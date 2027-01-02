import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { ATTENTION_KEY } from "../../lib/attention";
import { CATEGORIZE_STATUS_KEY } from "../../lib/categorize";
import { updatesQuery } from "../../lib/updates";
import type { components } from "../../api/schema";

/* What the Settings sections that edit GET/PUT /config share (#542): each
 * card keeps its own Save, which sends only that card's keys. */

export type ConfigOut = components["schemas"]["ConfigOut"];
export type ConfigUpdate = components["schemas"]["ConfigUpdate"];

export const selectClass = "h-9 w-full rounded-md border border-border bg-card px-2 text-sm";

export function useSaveConfig(onError: (message: string) => void) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: ConfigUpdate) => {
      const { error: err } = await api.PUT("/config", { body });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: (_data, body) => {
      const config = qc.invalidateQueries({ queryKey: ["config"] });
      // The household time zone decides the ledger day and how every
      // timestamp is shown (GET /clock).
      if (body.timezone !== undefined) qc.invalidateQueries({ queryKey: ["clock"] });
      // Which rows need review follows review_uncategorized (decision 141):
      // the registers' badges, the Dashboard's counts and search.
      if (body.review_uncategorized !== undefined)
        for (const key of ["needs-review", "register", "search"])
          qc.invalidateQueries({ queryKey: [key] });
      // Whether rows can be sent to the AI, and the daily limit's figures, follow
      // the provider, the model and the limit (#776).
      if (
        body.ai_provider !== undefined ||
        body.ai_model !== undefined ||
        body.ai_daily_limit !== undefined
      )
        qc.invalidateQueries({ queryKey: CATEGORIZE_STATUS_KEY });
      // Needs attention's counts follow both (#750): which rows need review,
      // and how far back uncategorized ones count.
      if (body.review_uncategorized !== undefined || body.attention_uncategorized_days !== undefined)
        qc.invalidateQueries({ queryKey: ATTENTION_KEY });
      // Scheduled transactions came or went on every account (#1674).
      if (body.schedule_materialize_days !== undefined) qc.invalidateQueries();
      if (body.update_checks_enabled !== undefined) {
        return Promise.all([config, qc.invalidateQueries({ queryKey: updatesQuery.queryKey })]);
      }
    },
    onError: (e) => onError(e.message),
  });
}

export function Saved({ visible }: { visible: boolean }) {
  return visible ? <p className="mt-2 text-sm text-success">Saved.</p> : null;
}

