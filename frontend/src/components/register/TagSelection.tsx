/* Tag… on a selection (#1728): which tags the selected rows have, and putting
 * tags on or taking them off all of them at once. The server says how many of
 * the selection have each tag and makes the change in one call, whole or not
 * at all; nothing is sent until Apply, except a new tag, which is created as
 * it is typed.
 *
 * A tick puts the tag on every row, a cleared one takes it off them, and a
 * dash says some have it: it is left alone unless it is clicked. */

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { findTags, sameName, tagsQuery, useCreateTag, type Tag } from "../../lib/tags";
import { Popover, PopoverClose, PopoverContent, PopoverTrigger } from "../Popover";
import { TagDot } from "../TagLabels";
import { Button, ErrorText, Input } from "../ui";
import type { SelectionRequest } from "./Selection";

type State = components["schemas"]["SelectionTagsOut"];
type Mark = "all" | "some" | "none";

const count = (n: number) => n.toLocaleString("en-US");

export function TagSelection({ request, disabled }: { request: SelectionRequest; disabled: boolean }) {
  const [open, setOpen] = useState(false);
  const [done, setDone] = useState("");
  return (
    <>
      <Popover open={open && !disabled} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button type="button" size="sm" variant="outline" disabled={disabled}>
            Tag…
          </Button>
        </PopoverTrigger>
        <PopoverContent aria-label="Tag the selected transactions" align="start" className="w-80 max-w-[calc(100vw-1rem)] p-2">
          <TagPicker
            request={request}
            onApplied={(changed) => {
              setOpen(false);
              setDone(`${count(changed)} ${changed === 1 ? "transaction" : "transactions"} changed`);
            }}
          />
        </PopoverContent>
      </Popover>
      <span aria-live="polite" className="sr-only">
        {done}
      </span>
    </>
  );
}

function TagPicker({ request, onApplied }: { request: SelectionRequest; onApplied: (changed: number) => void }) {
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const [picked, setPicked] = useState<ReadonlyMap<string, Mark>>(new Map());
  const list = useQuery(tagsQuery);
  const state = useQuery({
    queryKey: ["selection-tags", request],
    gcTime: 0,
    queryFn: async (): Promise<State> => {
      const { data, error } = await api.POST("/transactions/selection/tags/state", request);
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
  });
  const create = useCreateTag();
  const on = new Map(state.data?.tags.map((tag) => [tag.id, tag.count]));
  const total = state.data?.count ?? 0;
  // A tag only on lines of splits is listed with a count of 0: some have it.
  const was = (id: string): Mark => {
    const n = on.get(id);
    return n === undefined ? "none" : n >= total ? "all" : "some";
  };
  const now = (id: string) => picked.get(id) ?? was(id);
  const mark = (id: string, next: Mark) => setPicked((current) => new Map(current).set(id, next));
  // Some, then all, then none, then some again.
  const click = (id: string) => {
    const at = now(id);
    mark(id, at === "some" ? "all" : at === "none" && was(id) === "some" ? "some" : at === "none" ? "all" : "none");
  };
  const changes = [...picked].filter(([id, next]) => next !== was(id));
  const apply = useMutation({
    mutationFn: async () => {
      const { data, error } = await api.POST("/transactions/selection/tags", {
        params: request.params,
        body: {
          ...request.body,
          add: changes.filter(([, next]) => next === "all").map(([id]) => id),
          remove: changes.filter(([, next]) => next === "none").map(([id]) => id),
        },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data.changed;
    },
    onSuccess: (changed) => {
      void qc.invalidateQueries();
      onApplied(changed);
    },
  });

  const typed = text.trim();
  const all = list.data ?? [];
  // The tags the selection has come first, each part in the list's order.
  const shown = findTags(all, typed).sort((a, b) => Number(on.has(b.id)) - Number(on.has(a.id)));
  const offerCreate = typed !== "" && list.isSuccess && !all.some((tag) => sameName(tag.name, typed));
  const createTyped = () =>
    create.mutate(
      { name: typed },
      {
        onSuccess: (tag: Tag) => {
          // Listed at once; the list itself is read again behind it.
          qc.setQueryData(tagsQuery.queryKey, (old: Tag[] | undefined) =>
            old?.some((t) => t.id === tag.id) ? old : [...(old ?? []), tag],
          );
          mark(tag.id, "all");
          setText("");
        },
      },
    );
  const error = state.error ?? list.error ?? create.error ?? apply.error;

  return (
    <form
      className="flex flex-col gap-1"
      onSubmit={(event) => {
        event.preventDefault();
        if (changes.length > 0 && !apply.isPending) apply.mutate();
      }}
    >
      <Input
        aria-label="Find or create a tag"
        placeholder="Find or create a tag"
        autoComplete="off"
        value={text}
        onChange={(event) => {
          setText(event.target.value);
          create.reset();
        }}
        onKeyDown={(event) => {
          // With a name typed, Enter takes the first answer and never applies.
          if (event.key !== "Enter" || event.nativeEvent.isComposing || !typed) return;
          event.preventDefault();
          if (shown.length > 0) {
            mark(shown[0].id, "all");
            setText("");
          } else if (offerCreate && !create.isPending) createTyped();
        }}
      />
      {state.isPending && !state.error ? (
        <p role="status" className="px-2 py-1.5 text-muted-foreground">
          Loading…
        </p>
      ) : (
        state.data && (
          <ul aria-label="Tags" className="max-h-64 overflow-y-auto">
            {shown.map((tag) => {
              const mine = now(tag.id);
              const n = on.get(tag.id);
              return (
                <li key={tag.id}>
                  <label className="flex cursor-pointer items-center gap-2.5 rounded-md px-2 py-1.5 hover:bg-muted">
                    <input
                      type="checkbox"
                      className="size-4 shrink-0 accent-primary"
                      ref={(el) => {
                        if (el) el.indeterminate = mine === "some";
                      }}
                      checked={mine === "all"}
                      onChange={() => click(tag.id)}
                    />
                    <TagDot color={tag.color} />
                    <span className="min-w-0 grow break-words">{tag.name}</span>
                    {n !== undefined && (
                      <span className="shrink-0 text-xs text-muted-foreground">
                        {n >= total ? `all ${count(total)}` : n > 0 ? `${count(n)} of ${count(total)}` : "on split lines"}
                      </span>
                    )}
                  </label>
                </li>
              );
            })}
            {offerCreate && (
              <li>
                <button
                  type="button"
                  className="flex w-full items-center gap-2.5 rounded-md px-2 py-1.5 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  disabled={create.isPending}
                  onClick={createTyped}
                >
                  <Plus aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 break-words">Create “{typed}”</span>
                </button>
              </li>
            )}
          </ul>
        )
      )}
      {error && <ErrorText>{error.message}</ErrorText>}
      <div className="mt-1 flex justify-end gap-2">
        <PopoverClose asChild>
          <Button type="button" size="sm" variant="ghost">
            Cancel
          </Button>
        </PopoverClose>
        <Button type="submit" size="sm" disabled={changes.length === 0 || apply.isPending}>
          {apply.isPending ? "Applying…" : "Apply"}
        </Button>
      </div>
    </form>
  );
}
