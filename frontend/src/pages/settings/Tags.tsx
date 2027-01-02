import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { QueryState } from "../../components/QueryState";
import { RowMenu, focusSoon, useFocusOnClose } from "../../components/RowMenu";
import { TagName } from "../../components/TagLabels";
import { Hint } from "../../components/Tooltip";
import { Button, Card, CardTitle, ErrorText, Input, Table, Td, Th } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { TAG_COLORS, tagLink, tagsQuery, useCreateTag, type Tag, type TagColor } from "../../lib/tags";
import { cn } from "../../lib/utils";

const counted = (n: number, thing: string) => `${n.toLocaleString("en-US")} ${thing}${n === 1 ? "" : "s"}`;
const transactions = (n: number) => counted(n, "transaction");

/** What a tag is on, in words: "12 transactions, 1 scheduled transaction and
 * 2 rules", each kind only when there is one. */
function uses(tag: Tag): string {
  const kinds = [
    [tag.count, "transaction"],
    [tag.schedules, "scheduled transaction"],
    [tag.rules, "rule"],
  ] as const;
  const some = kinds.filter(([n]) => n > 0).map(([n, thing]) => counted(n, thing));
  return some.length > 1 ? `${some.slice(0, -1).join(", ")} and ${some[some.length - 1]}` : (some[0] ?? "");
}

/** Settings -> Tags (#1728): the tag list, most used first as the server
 * sends it, each tag with how many transactions have it. New tag and Edit
 * open the same form in the table; Merge into and Delete say how many
 * transactions, scheduled transactions and rules they touch before they do it. */
export default function Tags() {
  const list = useQuery(tagsQuery);
  const [adding, setAdding] = useState(false);
  const newButton = useFocusOnClose(adding);
  const create = useCreateTag();
  return (
    <Card>
      <div className="mb-4 flex items-center justify-between gap-2">
        <CardTitle className="mb-0">Your tags</CardTitle>
        <Button ref={newButton} type="button" size="sm" variant="outline" aria-expanded={adding} onClick={() => setAdding(true)}>
          New tag
        </Button>
      </div>
      <QueryState query={list} what="tags" empty="No tags yet." isEmpty={(tags) => tags.length === 0 && !adding}>
        {(tags) => (
          <Table className="min-w-[34rem]">
            <thead>
              <tr className="text-xs">
                <Th scope="col">Tag</Th>
                <Th scope="col">Description</Th>
                <Th scope="col" className="w-28 text-right">Transactions</Th>
                <Th scope="col" className="w-12">
                  <span className="sr-only">Actions</span>
                </Th>
              </tr>
            </thead>
            <tbody>
              {adding && (
                <FormRow>
                  <TagForm
                    label="New tag"
                    save={(draft) => create.mutateAsync(draft)}
                    onClose={() => setAdding(false)}
                  />
                </FormRow>
              )}
              {tags.map((tag) => (
                <TagRow key={tag.id} tag={tag} others={tags.filter((t) => t.id !== tag.id)} />
              ))}
            </tbody>
          </Table>
        )}
      </QueryState>
    </Card>
  );
}

const FormRow = ({ children }: { children: React.ReactNode }) => (
  <tr className="bg-background">
    <Td colSpan={4} className="py-3">
      {children}
    </Td>
  </tr>
);

function TagRow({ tag, others }: { tag: Tag; others: Tag[] }) {
  const qc = useQueryClient();
  const [form, setForm] = useState<"edit" | "merge" | null>(null);
  const menu = useFocusOnClose(form !== null);
  // Every row that shows the tag reads it again.
  const refresh = () => void qc.invalidateQueries();
  const params = { path: { tag_id: tag.id } };
  const remove = useMutation({
    mutationFn: async () => {
      const { error } = await api.DELETE("/tags/{tag_id}", { params });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: refresh,
  });

  if (form === "edit")
    return (
      <FormRow>
        <TagForm
          label={`Edit ${tag.name}`}
          tag={tag}
          save={async (draft) => {
            const { error } = await api.PATCH("/tags/{tag_id}", { params, body: draft });
            if (error) throw new Error(errorDetail(error));
            refresh();
          }}
          onClose={() => setForm(null)}
        />
      </FormRow>
    );
  return (
    <>
      <tr>
        <Td className="font-medium">
          <TagName tag={tag} />
        </Td>
        <Td className="text-muted-foreground">{tag.description}</Td>
        <Td className="text-right tabular-nums">
          <Link
            to={tagLink(tag.id)}
            aria-label={`${transactions(tag.count)} with ${tag.name}`}
            className="font-medium text-primary hover:underline"
          >
            {tag.count.toLocaleString("en-US")}
          </Link>
        </Td>
        <Td className="py-1 text-right">
          <RowMenu
            ref={menu}
            name={tag.name}
            actions={[
              { key: "edit", label: "Edit…", opensForm: true, onSelect: () => setForm("edit") },
              {
                key: "merge",
                label: "Merge into…",
                opensForm: true,
                disabled: others.length === 0,
                onSelect: () => setForm("merge"),
              },
              {
                key: "delete",
                label: "Delete…",
                destructive: true,
                disabled: remove.isPending,
                onSelect: () => {
                  const on = uses(tag);
                  const from = on ? ` It comes off ${on}.` : "";
                  const rules = tag.rules > 0 ? " A rule that does nothing else is deleted with it." : "";
                  if (window.confirm(`Delete “${tag.name}”?${from}${rules}`)) remove.mutate();
                },
              },
            ]}
          />
        </Td>
      </tr>
      {form === "merge" && (
        <FormRow>
          <MergeForm tag={tag} others={others} onDone={refresh} onClose={() => setForm(null)} />
        </FormRow>
      )}
      {remove.error && (
        <FormRow>
          <ErrorText>{remove.error.message}</ErrorText>
        </FormRow>
      )}
    </>
  );
}

type Draft = { name: string; color?: TagColor; description: string | null };

/** A tag's name, color and description. A new tag starts with no color
 * chosen: the server gives it the next one. */
function TagForm({
  label,
  tag,
  save,
  onClose,
}: {
  label: string;
  tag?: Tag;
  save: (draft: Draft) => Promise<unknown>;
  onClose: () => void;
}) {
  const colors = useId();
  const [name, setName] = useState(tag?.name ?? "");
  const [color, setColor] = useState<TagColor | undefined>(tag?.color);
  const [description, setDescription] = useState(tag?.description ?? "");
  const saving = useMutation({
    mutationFn: () => save({ name: name.trim(), ...(color ? { color } : {}), description: description.trim() || null }),
    onSuccess: onClose,
  });
  return (
    <form
      aria-label={label}
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        if (name.trim()) saving.mutate();
      }}
    >
      <div className="flex flex-wrap items-start gap-4 text-xs text-muted-foreground">
        <label className="flex w-full flex-col gap-1 sm:w-44">
          Name
          <Input ref={focusSoon} value={name} onChange={(event) => setName(event.target.value)} />
        </label>
        <fieldset>
          <legend className="mb-1">Colour</legend>
          <div className="flex h-9 items-center gap-1.5">
            {TAG_COLORS.map((c) => (
              <Hint key={c.value} text={c.label} announced>
                <label className="relative inline-flex size-6 cursor-pointer items-center justify-center">
                  <input
                    type="radio"
                    name={colors}
                    aria-label={c.label}
                    className="peer absolute inset-0 cursor-pointer opacity-0"
                    checked={color === c.value}
                    onChange={() => setColor(c.value)}
                  />
                  <span
                    aria-hidden="true"
                    className={cn(
                      "size-5 rounded-full peer-focus-visible:outline-2 peer-focus-visible:outline-offset-4 peer-focus-visible:outline-ring",
                      color === c.value && "ring-2 ring-foreground ring-offset-2 ring-offset-background",
                    )}
                    style={{ backgroundColor: `var(--tag-${c.value})` }}
                  />
                </label>
              </Hint>
            ))}
          </div>
        </fieldset>
        <label className="flex min-w-48 grow flex-col gap-1">
          Description (optional)
          <Input value={description} onChange={(event) => setDescription(event.target.value)} />
        </label>
      </div>
      {saving.error && <ErrorText>{saving.error.message}</ErrorText>}
      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={!name.trim() || saving.isPending}>
          Save
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

function MergeForm({
  tag,
  others,
  onDone,
  onClose,
}: {
  tag: Tag;
  others: Tag[];
  onDone: () => void;
  onClose: () => void;
}) {
  const [into, setInto] = useState("");
  const merge = useMutation({
    mutationFn: async () => {
      const { error } = await api.POST("/tags/{tag_id}/merge", {
        params: { path: { tag_id: tag.id } },
        body: { into },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      onClose();
      onDone();
    },
  });
  const target = others.find((t) => t.id === into);
  const on = uses(tag);
  return (
    <form
      aria-label={`Merge ${tag.name} into another tag`}
      className="space-y-2"
      onSubmit={(event) => {
        event.preventDefault();
        if (target) merge.mutate();
      }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-2">
          <span>
            Merge <span className="font-medium">{tag.name}</span> into
          </span>
          <select
            ref={focusSoon}
            className="h-8 max-w-56 rounded-md border border-border bg-card px-2 text-sm"
            value={into}
            onChange={(event) => setInto(event.target.value)}
          >
            <option value="">Choose a tag</option>
            {others.map((t) => (
              <option key={t.id} value={t.id}>
                {t.name}
              </option>
            ))}
          </select>
        </label>
        <Button type="submit" size="sm" disabled={!target || merge.isPending}>
          Merge
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
      </div>
      {target && (
        <p className="text-xs text-muted-foreground">
          {on && `${on} ${tag.count + tag.schedules + tag.rules === 1 ? "gets" : "get"} ${target.name}. `}
          {tag.name} is deleted.
        </p>
      )}
      {merge.error && <ErrorText>{merge.error.message}</ErrorText>}
    </form>
  );
}
