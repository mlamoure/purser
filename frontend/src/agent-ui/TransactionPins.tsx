import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pin } from "lucide-react";
import { useAgentUi } from "./AgentProvider";
import { getPins, pinsKey, type Pins } from "./panelClient";

/** The row pins (threads queued, claimed or answered in the last seven
 * days), refreshed when the first of them lapses. */
function usePins<Key extends keyof Pins>(which: Key, enabled: boolean) {
  const ui = useAgentUi();
  const queryClient = useQueryClient();
  const pins = useQuery({
    queryKey: pinsKey,
    queryFn: ({ signal }) => getPins(signal),
    enabled: !!ui?.settings?.enabled && enabled,
    select: (all) => all[which],
  }).data;
  useEffect(() => {
    if (!pins?.size) return;
    const next = Math.min(...[...pins.values()].map((pin) => pin.expiresAt ?? Infinity));
    if (Number.isFinite(next)) {
      const timeout = window.setTimeout(() => {
        void queryClient.invalidateQueries({ queryKey: pinsKey });
      }, Math.max(1_000, next - Date.now()));
      return () => window.clearTimeout(timeout);
    }
  }, [pins, queryClient]);
  return pins;
}

export const useTransactionPins = (hasTransactions: boolean) => usePins("transactions", hasTransactions);

/** Holding pins (#1341 2c), keyed by `holdingPinKey`. */
export const useHoldingPins = (hasHoldings: boolean) => usePins("holdings", hasHoldings);

export function TransactionPin({ threadId, payee }: { threadId?: string; payee: string }) {
  const ui = useAgentUi();
  if (!threadId || !ui?.settings?.enabled) return null;
  return (
    <button
      type="button"
      aria-label={"Open agent request about " + payee}
      onClick={() => ui.openPanel(threadId)}
      className="mr-1 inline-flex size-5 shrink-0 items-center justify-center rounded-full bg-agent text-agent-foreground align-middle focus-visible:ring-2 focus-visible:ring-agent"
    >
      <Pin size={12} aria-hidden="true" />
    </button>
  );
}
