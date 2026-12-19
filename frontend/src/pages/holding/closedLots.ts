import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";

/** The reads a voided closed lot changes: the lots, the lot it drew on,
 * the realized gains and the holding's figures. */
function refreshAfterVoid(qc: QueryClient) {
  for (const key of ["position-lots", "lot", "realized-gains", "holdings-summary", "holdings-portfolio", "positions"]) {
    qc.invalidateQueries({ queryKey: [key] });
  }
}

/** Void a closed lot a capture recorded (decision 366), behind a confirmation. */
export function useVoidClosedLot() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.POST("/lot-dispositions/{disposition_id}/void", {
        params: { path: { disposition_id: id } },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => refreshAfterVoid(qc),
  });
}

export const VOID_CLOSED_CONFIRM = "Void this closed lot? It stays in the history and counts for nothing.";
