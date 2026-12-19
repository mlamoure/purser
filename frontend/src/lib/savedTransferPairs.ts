/* The transfer pairs a save answered (decision 242): a row a person or an
 * agent just entered shows its recommendation at once, before the matching
 * pass gives it a card (`TransactionOut.transfer_card`, decision 417). Kept
 * in the query cache only — nothing fetches it — until the pair is linked
 * or rejected here, or the page reloads. */

import { useQuery, type QueryClient } from "@tanstack/react-query";
import type { components } from "../api/schema";

type TransferCandidateOut = components["schemas"]["TransferCandidateOut"];

const KEY = ["saved-transfer-pairs"] as const;

const samePair = (a: TransferCandidateOut, b: { outgoing_id: string; incoming_id: string }) =>
  a.outgoing_id === b.outgoing_id && a.incoming_id === b.incoming_id;

export function useSavedTransferPairs(): TransferCandidateOut[] {
  return useQuery({
    queryKey: KEY,
    queryFn: (): TransferCandidateOut[] => [],
    // Written by a save, never fetched: a refresh of every query keeps it.
    enabled: false,
    initialData: [],
  }).data;
}

export function addSavedTransferPairs(qc: QueryClient, found: TransferCandidateOut[]): void {
  if (found.length === 0) return;
  qc.setQueryData<TransferCandidateOut[]>(KEY, (old) => [
    ...(old ?? []).filter((c) => !found.some((f) => samePair(c, f))),
    ...found,
  ]);
}

export function dropSavedTransferPair(
  qc: QueryClient,
  pair: { outgoing_id: string; incoming_id: string },
): void {
  qc.setQueryData<TransferCandidateOut[]>(KEY, (old) => (old ?? []).filter((c) => !samePair(c, pair)));
}
