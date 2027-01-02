/* A row's tags (#1728, decision 512): a colored dot and the name, in the
 * quiet text style, under the category. Each is a link to everything with
 * that tag; its description, when it has one, is the tooltip. A row with no
 * tag renders nothing, so it costs no height. */

import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { tagLink, tagsQuery, type TagBrief, type TagColor } from "../lib/tags";
import { cn } from "../lib/utils";
import { Hint } from "./Tooltip";

export function TagDot({ color, className }: { color: TagColor; className?: string }) {
  return (
    <span
      aria-hidden="true"
      data-color={color}
      className={cn("size-2 shrink-0 rounded-full", className)}
      style={{ backgroundColor: `var(--tag-${color})` }}
    />
  );
}

/** A dot and a name: not a control (a split's card, a picker's option). */
export function TagName({ tag, className }: { tag: Pick<TagBrief, "name" | "color">; className?: string }) {
  return (
    <span className={cn("inline-flex min-w-0 items-center gap-1.5", className)}>
      <TagDot color={tag.color} />
      <span className="min-w-0 break-words">{tag.name}</span>
    </span>
  );
}

/** A tag menu's options: every tag, in the list's order. One the address names
 * that the list lacks is still loading, or was deleted since the link was made. */
export function TagOptions({ value }: { value: string }) {
  const { data = [], isSuccess } = useQuery(tagsQuery);
  return (
    <>
      {value && !data.some((tag) => tag.id === value) && <option value={value}>{isSuccess ? "Deleted tag" : "…"}</option>}
      {data.map((tag) => (
        <option key={tag.id} value={tag.id}>
          {tag.name}
        </option>
      ))}
    </>
  );
}

/** `tags` in the order the server sent them. */
export function TagLabels({ tags, className }: { tags: readonly TagBrief[]; className?: string }) {
  return tags.length > 0 ? <Labels tags={tags} className={className} /> : null;
}

/** The descriptions are in the tag list, which only a row with a tag reads. */
function Labels({ tags, className }: { tags: readonly TagBrief[]; className?: string }) {
  const list = useQuery(tagsQuery).data;
  return (
    <ul aria-label="Tags" className={cn("flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-muted-foreground", className)}>
      {tags.map((tag) => (
        <li key={tag.id} className="min-w-0">
          <Hint text={list?.find((t) => t.id === tag.id)?.description} side="bottom" align="start">
            <Link
              to={tagLink(tag.id)}
              className="inline-flex rounded-sm hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <TagName tag={tag} />
            </Link>
          </Hint>
        </li>
      ))}
    </ul>
  );
}
