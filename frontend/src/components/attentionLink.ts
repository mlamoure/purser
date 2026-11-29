/** The Dashboard's addressable locations (#719, decision 148). The MCP
 * `needs_attention` tool hands out links that carry ids only:
 *
 * - `/?attention=<group>&card=<id>` opens the Needs attention card with that
 *   group expanded (a suggestion kind, `late_bills`, `auto_confirmed` or
 *   `review`) and that card scrolled into view;
 * - `/?attention=review&account=<id>[&transaction=<id>][&status=pending]`
 *   forwards to that account's register filtered to the rows that need
 *   review (or to an agent's pending rows), with the row scrolled into view.
 *   The link lands on `/` because a browser that loads `/accounts/<id>`
 *   directly reaches the REST route of that path, not the admin UI.
 *
 * Both are path-style like `present`'s links: main.tsx moves the root's
 * query into the hash route before the router starts (lib/hashRoute.ts).
 */
import { useEffect } from "react";
import { useSearchParams } from "react-router-dom";

export function useAttentionTarget(): { group: string | null; card: string | null } {
  const [params] = useSearchParams();
  return { group: params.get("attention"), card: params.get("card") };
}

/** The DOM id of a linked card: a suggestion, a late bill or a match. */
export const attentionCardId = (id: string) => `attention-card-${id}`;

/** Scroll the linked card into view once `ready` (its row is rendered). */
export function useScrollToCard(card: string | null, ready: boolean) {
  useEffect(() => {
    if (card && ready)
      document.getElementById(attentionCardId(card))?.scrollIntoView?.({ block: "center" });
  }, [card, ready]);
}

/** A linked card stands out until the person moves on. */
export const linkedCardClass = "rounded-lg ring-2 ring-primary ring-offset-2";

/** Where a review link forwards: the register path, or null for any other link. */
export function reviewRedirect(params: URLSearchParams): string | null {
  const account = params.get("account");
  if (params.get("attention") !== "review" || !account) return null;
  const query = new URLSearchParams(
    params.get("status") === "pending" ? { status: "pending" } : { needs_review: "true" },
  );
  const transaction = params.get("transaction");
  if (transaction) query.set("transaction", transaction);
  return `/accounts/${encodeURIComponent(account)}?${query}`;
}
