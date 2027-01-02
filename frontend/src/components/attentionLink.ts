/** Needs attention's addressable locations (#719, #750; decisions 148 and
 * 154). The MCP `needs_attention` tool hands out links that carry ids only:
 *
 * - `/needs-attention?type=<type>&card=<id>` opens the Needs attention page
 *   on that type’s tab, with that line open and scrolled into view;
 * - `/?attention=<key>&card=<id>`, the Dashboard links issued before #750,
 *   forward to the page with the same key as its type: the page resolves an
 *   old group key to its type through the summary's `legacy_keys`;
 * - `/?attention=review&account=<id>[&transaction=<id>]`
 *   forwards to that account's register filtered to the rows that need
 *   review, with the row scrolled into view.
 *   The link lands on `/` because a browser that loads `/accounts/<id>`
 *   directly reaches the REST route of that path, not the Purser UI.
 * - `/?attention=feed&account=<id>` forwards to that account's page with its
 *   feed settings in view (a sign change's item, #638).
 * - `/?attention=holdings&account=<id>` forwards to that account's Holdings
 *   tab (a stale prices item, #1457).
 * - `/?attention=transactions&q=<search>[&account=<id>]` forwards to the
 *   Transactions page with that search (Other uncategorized transactions,
 *   #796): a browser that loads `/transactions` directly reaches the REST
 *   route of that path.
 *
 * All are path-style like `present`'s links: main.tsx moves the path and its
 * query into the hash route before the router starts (lib/hashRoute.ts).
 */
import { useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import { attentionPath } from "../lib/attention";

/** The page's `type` and `card` parameters. */
export function useAttentionTarget(): { type: string | null; card: string | null } {
  const [params] = useSearchParams();
  return { type: params.get("type"), card: params.get("card") };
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
  const query = new URLSearchParams({ needs_review: "true" });
  const transaction = params.get("transaction");
  if (transaction) query.set("transaction", transaction);
  return `/accounts/${encodeURIComponent(account)}?${query}`;
}

/** Where a feed-settings link forwards: the account's page with its feed
 * settings in view, or null for any other link. */
export function feedSettingsRedirect(params: URLSearchParams): string | null {
  const account = params.get("account");
  if (params.get("attention") !== "feed" || !account) return null;
  return `/accounts/${encodeURIComponent(account)}?feed_settings=1`;
}

/** An account's Holdings tab. */
export const holdingsTabPath = (accountId: string) =>
  `/accounts/${encodeURIComponent(accountId)}?tab=holdings`;

/** Where a holdings link forwards: the account's Holdings tab, or null for
 * any other link. */
export function holdingsRedirect(params: URLSearchParams): string | null {
  const account = params.get("account");
  if (params.get("attention") !== "holdings" || !account) return null;
  return holdingsTabPath(account);
}

/** Where a transactions link forwards: the Transactions page with the
 * link's search and account, or null for any other link. */
export function transactionsRedirect(params: URLSearchParams): string | null {
  if (params.get("attention") !== "transactions") return null;
  const query = new URLSearchParams();
  for (const key of ["q", "account"]) {
    const value = params.get(key);
    if (value) query.set(key, value);
  }
  const search = query.toString();
  return `/transactions${search ? `?${search}` : ""}`;
}

/** Where a Dashboard link with `attention=` forwards: the register for a
 * review link with an account, the account's feed settings for a feed link,
 * the account's Holdings tab for a holdings link, the Transactions page for
 * a transactions link, else the Needs attention
 * page with that key as its type (and the card kept); null for a plain
 * Dashboard visit. */
export function attentionRedirect(params: URLSearchParams): string | null {
  const review =
    reviewRedirect(params) ??
    feedSettingsRedirect(params) ??
    holdingsRedirect(params) ??
    transactionsRedirect(params);
  if (review) return review;
  const key = params.get("attention");
  return key ? attentionPath(key, params.get("card")) : null;
}
