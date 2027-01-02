/* Tags (#1728, decision 510): a person's labels beside the category. The
 * server orders the list, picks a new tag's color and decides what a tag
 * finds; here are the one read every control shares, the names of the eight
 * colors and the links to a tag's transactions. */

import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";

export type Tag = components["schemas"]["TagOut"];
/** A tag as a transaction or a split line carries it. */
export type TagBrief = components["schemas"]["TagBrief"];
export type TagColor = TagBrief["color"];

/** The eight colors, in the order the server gives them out. */
export const TAG_COLORS: readonly { value: TagColor; label: string }[] = [
  { value: "grey", label: "Grey" },
  { value: "blue", label: "Blue" },
  { value: "teal", label: "Teal" },
  { value: "green", label: "Green" },
  { value: "olive", label: "Olive" },
  { value: "amber", label: "Amber" },
  { value: "rust", label: "Rust" },
  { value: "pink", label: "Pink" },
];

/** Every tag, most used first. Its key starts with "tags", which a change of
 * the list invalidates. */
export const tagsQuery = queryOptions({
  queryKey: ["tags"],
  queryFn: async (): Promise<Tag[]> => {
    const { data, error } = await api.GET("/tags");
    if (error) throw new Error(errorDetail(error));
    return data ?? [];
  },
});

/** The tag an address names, by its id or by its name in any case, as the API
 * takes it. `gone`: the list is here and has no such tag. */
export function useTagNamed(ref: string): { tag: Tag | undefined; gone: boolean } {
  const list = useQuery(tagsQuery);
  const tag = ref ? list.data?.find((t) => t.id === ref || sameName(t.name, ref)) : undefined;
  return { tag, gone: ref !== "" && !tag && list.isSuccess && !list.isFetching };
}

/** Everything with a tag: the Transactions page, filtered to it. */
export const tagLink = (id: string) => `/transactions?tag=${encodeURIComponent(id)}`;

/** A tag's name as the server compares it: no case, one space for a run. */
export const sameName = (a: string, b: string) => plain(a) === plain(b);
const plain = (name: string) => name.trim().replace(/\s+/g, " ").toLocaleLowerCase();

/** The tags `typed` finds, in the list's order: all of them for no text. */
export function findTags<T extends { name: string }>(tags: readonly T[], typed: string): T[] {
  const text = plain(typed);
  return tags.filter((tag) => plain(tag.name).includes(text));
}

export const tagIds = (tags: readonly { id: string }[]) => tags.map((tag) => tag.id);

/** Whether two lists hold the same tags, whatever their order. */
export const sameTags = (a: readonly { id: string }[], b: readonly { id: string }[]) =>
  tagIds(a).sort().join() === tagIds(b).sort().join();

/** Create the tag a person typed: a call of its own (decision 511), so a
 * write only ever names a tag that exists. */
export function useCreateTag() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: components["schemas"]["TagCreate"]) => {
      const { data, error } = await api.POST("/tags", { body });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["tags"] }),
  });
}
