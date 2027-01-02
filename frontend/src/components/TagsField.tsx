/* The Tags field (#1728): the tags something has, each with its own remove
 * button, and a text box that finds a tag or creates one, on PayeeInput's
 * pattern (a combobox whose list is in a portal). The form owns the value and
 * saves it; only creating a tag is a call of its own, made as it is chosen.
 *
 * Keys: Down and Up move through the list, Enter takes the highlighted tag
 * (never sends the form while there is text), Tab takes it and moves on,
 * Backspace in an empty box removes the last tag, Escape closes the list.
 * Text left in the box is not a tag: a tag's full name is taken when the
 * focus leaves, and for anything else the browser stops the form and says
 * why, so a typed tag is never dropped without a word. */

import { useId, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Plus, X } from "lucide-react";
import { findTags, sameName, tagsQuery, useCreateTag, type Tag, type TagBrief } from "../lib/tags";
import { cn } from "../lib/utils";
import { Popover, PopoverAnchor, PopoverContent } from "./Popover";
import { TagDot, TagName } from "./TagLabels";
import { ErrorText } from "./ui";

const UNFINISHED = "Choose a tag from the list or create this one, or clear the text.";

/** For a form that is not a `<form>`: whether every Tags field inside is
 * finished, saying so at the first one that is not. */
export function tagsFinished(within: HTMLElement | null): boolean {
  const left = within?.querySelector<HTMLInputElement>("input[data-tags-field]:invalid");
  left?.reportValidity();
  return !left;
}

export function TagsField({
  value,
  onChange,
  label,
  showLabel = true,
  placeholder,
  disabled,
  className,
  boxClassName,
}: {
  value: readonly TagBrief[];
  onChange: (tags: TagBrief[]) => void;
  /** The field's name, over it unless `showLabel` is false. */
  label: string;
  showLabel?: boolean;
  /** Shown while there is no tag. */
  placeholder?: string;
  disabled?: boolean;
  className?: string;
  /** Sizes the box as the form's other fields are. */
  boxClassName?: string;
}) {
  const id = useId();
  const listId = `${id}-list`;
  const input = useRef<HTMLInputElement>(null);
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [said, setSaid] = useState("");
  const tags = useQuery({ ...tagsQuery, enabled: open || text !== "" });
  const create = useCreateTag();

  const typed = text.trim();
  const has = (tag: { id: string }) => value.some((v) => v.id === tag.id);
  const all = tags.data ?? [];
  const exact = all.find((tag) => sameName(tag.name, typed));
  const found = findTags(all, typed).filter((tag) => !has(tag));
  // The tag of exactly this name comes first: Enter takes the first.
  const shown = exact && !has(exact) ? [exact, ...found.filter((tag) => tag !== exact)] : found;
  const offerCreate = typed !== "" && tags.isSuccess && !exact;
  const options = shown.length + Number(offerCreate);
  const listed = open && !disabled && options > 0;
  const at = Math.min(active, options - 1);
  const optionId = (i: number) => `${listId}-${i}`;

  const close = () => {
    setOpen(false);
    setActive(-1);
  };
  const add = (tag: Tag | TagBrief) => {
    setText("");
    close();
    create.reset();
    if (has(tag)) return;
    setSaid(`${tag.name} added`);
    onChange([...value, { id: tag.id, name: tag.name, color: tag.color }]);
  };
  const remove = (tag: TagBrief) => {
    setSaid(`${tag.name} removed`);
    onChange(value.filter((v) => v.id !== tag.id));
    input.current?.focus();
  };
  const choose = (i: number) => {
    if (i < shown.length) add(shown[i]);
    else if (!create.isPending) create.mutate({ name: typed }, { onSuccess: add });
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    // Enter and the arrows belong to an input method while it composes.
    if (event.nativeEvent.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setOpen(true);
      if (!listed) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive(at < 0 ? (step > 0 ? 0 : options - 1) : (at + step + options) % options);
    } else if (event.key === "Enter" && (typed !== "" || (listed && at >= 0))) {
      event.preventDefault();
      if (listed && at >= 0) choose(at);
    } else if (event.key === "Tab" && !event.shiftKey && listed && at >= 0) {
      choose(at);
    } else if (event.key === "Backspace" && text === "" && value.length > 0) {
      remove(value[value.length - 1]);
    }
  };

  return (
    <div className={cn("flex min-w-0 flex-col gap-1", className)}>
      {showLabel && (
        <label htmlFor={id} className="text-xs text-muted-foreground">
          {label}
        </label>
      )}
      <Popover open={listed} onOpenChange={(next) => !next && close()}>
        <PopoverAnchor asChild>
          <div
            className={cn(
              "flex min-h-9 w-full flex-wrap items-center gap-1 rounded-md border border-border bg-card px-2 py-1 text-sm shadow-sm focus-within:outline-none focus-within:ring-2 focus-within:ring-ring",
              disabled && "opacity-50",
              boxClassName,
            )}
            onMouseDown={(event) => {
              // A press between the tags goes to the text box, as in any field.
              if (event.target !== event.currentTarget) return;
              event.preventDefault();
              input.current?.focus();
              setOpen(true);
            }}
          >
            {value.map((tag) => (
              <span key={tag.id} className="inline-flex max-w-full items-center rounded bg-muted pl-2 text-foreground">
                <TagName tag={tag} />
                <button
                  type="button"
                  aria-label={`Remove ${tag.name}`}
                  disabled={disabled}
                  className="rounded p-1 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  onClick={() => remove(tag)}
                >
                  <X aria-hidden="true" className="size-3.5" />
                </button>
              </span>
            ))}
            <input
              ref={(el) => {
                input.current = el;
                el?.setCustomValidity(typed ? UNFINISHED : "");
              }}
              id={id}
              data-tags-field=""
              role="combobox"
              autoComplete="off"
              aria-label={showLabel ? undefined : label}
              aria-autocomplete="list"
              aria-expanded={listed}
              aria-controls={listed ? listId : undefined}
              aria-activedescendant={listed && at >= 0 ? optionId(at) : undefined}
              aria-describedby={value.length > 0 ? `${id}-has` : undefined}
              disabled={disabled}
              readOnly={create.isPending}
              placeholder={value.length === 0 ? placeholder : undefined}
              className="min-w-8 flex-1 bg-transparent px-1 py-0.5 outline-none"
              value={text}
              onChange={(event) => {
                const next = event.target.value;
                setText(next);
                create.reset();
                setOpen(true);
                // Typing highlights the best answer, so Enter takes it.
                setActive(next.trim() ? 0 : -1);
              }}
              onClick={() => setOpen(true)}
              onKeyDown={onKeyDown}
              onBlur={() => {
                if (exact) add(exact);
                close();
              }}
            />
          </div>
        </PopoverAnchor>
        <PopoverContent
          id={listId}
          role="listbox"
          aria-label="Tags"
          align="start"
          className="max-h-64 min-w-[max(12rem,var(--radix-popover-trigger-width))] max-w-80 overflow-y-auto p-1"
          // The focus stays in the field, whose blur closes the list.
          onOpenAutoFocus={(event) => event.preventDefault()}
          onCloseAutoFocus={(event) => event.preventDefault()}
          onInteractOutside={(event) => event.preventDefault()}
          onMouseDown={(event) => event.preventDefault()}
        >
          {shown.map((tag, i) => (
            <Option key={tag.id} id={optionId(i)} active={i === at} onChoose={() => choose(i)}>
              <TagDot color={tag.color} />
              <span className="min-w-0">
                <span className="break-words">{tag.name}</span>
                {tag.description && (
                  <span className="block truncate text-xs text-muted-foreground">{tag.description}</span>
                )}
              </span>
            </Option>
          ))}
          {offerCreate && (
            <Option id={optionId(shown.length)} active={at === shown.length} onChoose={() => choose(shown.length)}>
              <Plus aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
              <span className="min-w-0 break-words">Create “{typed}”</span>
            </Option>
          )}
        </PopoverContent>
      </Popover>
      {value.length > 0 && (
        <span id={`${id}-has`} className="sr-only">
          {value.map((tag) => tag.name).join(", ")}
        </span>
      )}
      <span aria-live="polite" className="sr-only">
        {said}
      </span>
      {(create.error ?? tags.error) && <ErrorText>{(create.error ?? tags.error)?.message}</ErrorText>}
    </div>
  );
}

function Option({
  id,
  active,
  onChoose,
  children,
}: {
  id: string;
  active: boolean;
  onChoose: () => void;
  children: React.ReactNode;
}) {
  return (
    <div
      id={id}
      role="option"
      aria-selected={active}
      ref={(el) => {
        if (active) el?.scrollIntoView?.({ block: "nearest" });
      }}
      className={cn(
        "flex cursor-default select-none items-center gap-2 rounded-md px-2 py-1.5 hover:bg-muted",
        active && "bg-muted",
      )}
      onClick={onChoose}
    >
      {children}
    </div>
  );
}
