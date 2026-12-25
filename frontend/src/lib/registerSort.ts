/* The order of a list of transactions (#1589, decision 451): the address
 * carries the API's own `sort` and `direction`, as it does `status`
 * (lib/registerViews.ts), and the server sorts. No `sort` is the usual order,
 * newest first. */

import { hashKey, type Query } from "@tanstack/react-query";
import type { paths } from "../api/schema";

type ListQuery = NonNullable<paths["/transactions"]["get"]["parameters"]["query"]>;
export type SortKey = NonNullable<ListQuery["sort"]>;
export type SortOrder = { sort: SortKey; direction: NonNullable<ListQuery["direction"]> };

/** What a header's first click asks for: the newest, the largest, A to Z, and
 * what is not cleared. */
const FIRST: Record<SortKey, SortOrder["direction"]> = {
  date: "desc",
  amount: "desc",
  payee: "asc",
  category: "asc",
  cleared: "asc",
};

const isUsual = (order: SortOrder) => order.sort === "date" && order.direction === "desc";

export function readOrder(params: URLSearchParams): SortOrder {
  const sort = params.get("sort");
  if (!sort || !Object.hasOwn(FIRST, sort)) return { sort: "date", direction: "desc" };
  return { sort: sort as SortKey, direction: params.get("direction") === "asc" ? "asc" : "desc" };
}

export function writeOrder(params: URLSearchParams, order: SortOrder) {
  for (const key of ["sort", "direction"] as const) {
    if (isUsual(order)) params.delete(key);
    else params.set(key, order[key]);
  }
}

/** What a click on `sort`'s header asks for. */
export function nextOrder(order: SortOrder, sort: SortKey): SortOrder {
  if (order.sort !== sort) return { sort, direction: FIRST[sort] };
  return { sort, direction: order.direction === "asc" ? "desc" : "asc" };
}

/** What the list is asked for: nothing for the usual order. */
export const orderQuery = (order: SortOrder): Partial<SortOrder> => (isUsual(order) ? {} : order);

/** `placeholderData` of a list whose query key ends with its offset and its
 * order: while another order of the same rows loads, the rows stay on screen
 * and the header clicked keeps its focus. Any other change shows the loading
 * line, as before. */
export function keepWhileSorting(key: readonly unknown[]) {
  return <T, Q>(last: T | undefined, query?: Pick<Query<Q>, "queryKey">): T | undefined => {
    const before = query?.queryKey;
    if (!before || hashKey([before.at(-1)]) === hashKey([key.at(-1)])) return undefined;
    return hashKey(before.slice(0, -2)) === hashKey(key.slice(0, -2)) ? last : undefined;
  };
}
