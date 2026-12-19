import { useEffect, useId, useRef, useState } from "react";
import { ArrowDown, ArrowUp, X } from "lucide-react";
import {
  CATALOG,
  COLUMN_KEYS,
  MAX_COLUMNS,
  MAX_NAME,
  MAX_SAVED_SETS,
  MIN_COLUMNS,
  newSetId,
  type ColumnKey,
  type SavedSet,
} from "../lib/holdingColumns";
import { Button, Input, Label } from "./ui";

/** Customize the Holdings columns (#1347, decision 372): a name and two to
 * eight columns from the catalog, Value always among them, in the order
 * the up and down buttons give. Editing a saved set renames, reorders or
 * deletes it; from a built-in set it starts a new one with that set's
 * columns. The sets are kept in this browser. */
export function ColumnSetDialog({ set, start, full, trigger, onSave, onDelete, onClose }: {
  /** The saved set to edit; none: a new set. */
  set?: SavedSet;
  /** A new set's first columns. */
  start: readonly ColumnKey[];
  /** This browser already keeps the most sets it can. */
  full: boolean;
  /** Where focus returns when the dialog closes. */
  trigger?: HTMLElement | null;
  onSave: (set: SavedSet) => void;
  onDelete: (id: string) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const [name, setName] = useState(set?.name ?? "");
  const [chosen, setChosen] = useState<ColumnKey[]>(() => [...(set?.columns ?? start)]);
  // Where the last move put a column, said in the status line until the
  // next change; and the arrow to focus once the list has redrawn.
  const [moved, setMoved] = useState<string | null>(null);
  const [focusNext, setFocusNext] = useState<string | null>(null);
  const arrows = useRef(new Map<string, HTMLButtonElement>());

  useEffect(() => {
    const panel = dialog.current;
    if (!panel) return;
    panel.showModal();
    return () => {
      panel.close();
      if (trigger?.isConnected) trigger.focus();
    };
  }, [trigger]);

  useEffect(() => {
    if (focusNext) arrows.current.get(focusNext)?.focus();
  }, [focusNext, chosen]);

  const toggle = (key: ColumnKey, on: boolean) => {
    setMoved(null);
    setChosen((current) => (on ? [...current, key] : current.filter((k) => k !== key)));
  };
  /** Moves a column one place and keeps focus on its arrow, or on the other
   * one when the column has reached the end. */
  const move = (key: ColumnKey, by: -1 | 1) => {
    const index = chosen.indexOf(key);
    const next = [...chosen];
    [next[index], next[index + by]] = [next[index + by], next[index]];
    const to = index + by;
    const end = by < 0 ? to === 0 : to === next.length - 1;
    setChosen(next);
    setMoved(`${CATALOG[key].label} moved to ${to + 1} of ${next.length}`);
    setFocusNext(`${key}:${end ? (by < 0 ? "down" : "up") : by < 0 ? "up" : "down"}`);
  };

  const count = chosen.length;
  const sized = count >= MIN_COLUMNS && count <= MAX_COLUMNS;
  const named = name.trim() !== "";
  const blocked = !set && full;
  const canSave = sized && named && !blocked;
  const rows = [...chosen, ...COLUMN_KEYS.filter((key) => !chosen.includes(key))];

  return (
    <dialog
      ref={dialog}
      aria-labelledby={heading}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      className="m-auto w-[calc(100%-2rem)] max-w-md rounded-lg border border-border bg-card p-0 text-card-foreground shadow-lg backdrop:bg-foreground/40"
    >
      <form className="space-y-4 p-4 sm:p-5"
        onSubmit={(event) => {
          event.preventDefault();
          if (canSave) onSave({ id: set?.id ?? newSetId(), name: name.trim(), columns: chosen });
        }}>
        <header className="flex items-start justify-between gap-3">
          <h2 id={heading} className="text-lg font-semibold">{set ? "Edit column set" : "New column set"}</h2>
          <Button type="button" variant="ghost" className="min-h-11 shrink-0 px-2" onClick={onClose}>
            <X aria-hidden="true" className="size-4" /> Close
          </Button>
        </header>
        <div className="space-y-1.5">
          <Label htmlFor={`${heading}-name`}>Name</Label>
          <Input id={`${heading}-name`} value={name} maxLength={MAX_NAME}
            onChange={(event) => { setMoved(null); setName(event.target.value); }} />
        </div>
        <fieldset className="space-y-1">
          <legend className="mb-1 text-sm font-medium">Columns</legend>
          <ul aria-label="Columns" className="divide-y divide-border rounded-md border border-border">
            {rows.map((key) => {
              const index = chosen.indexOf(key);
              const on = index >= 0;
              const label = CATALOG[key].label;
              return (
                <li key={key} className="flex items-center gap-2 px-2 py-0.5">
                  <label className="flex min-h-11 flex-1 cursor-pointer items-center gap-2 text-sm">
                    <input className="size-4 accent-primary" type="checkbox" checked={on}
                      // Value is in every set: the Cash rows and the account
                      // heading put their figure there.
                      disabled={key === "value"}
                      aria-describedby={key === "value" ? `${heading}-value` : undefined}
                      onChange={(event) => toggle(key, event.target.checked)} />
                    {label}
                    {CATALOG[key].period && <span className="text-xs text-muted-foreground">for the period</span>}
                  </label>
                  {key === "value" && (
                    <span id={`${heading}-value`} className="text-xs text-muted-foreground">always shown</span>
                  )}
                  {on && (
                    <span className="flex gap-0.5">
                      {(["up", "down"] as const).map((way) => (
                        <Button key={way} type="button" variant="ghost" size="sm" className="size-11 px-0"
                          aria-label={`Move ${label} ${way}`}
                          ref={(button) => {
                            if (button) arrows.current.set(`${key}:${way}`, button);
                            else arrows.current.delete(`${key}:${way}`);
                          }}
                          disabled={way === "up" ? index === 0 : index === count - 1}
                          onClick={() => move(key, way === "up" ? -1 : 1)}>
                          {way === "up" ? <ArrowUp aria-hidden="true" className="size-4" /> : <ArrowDown aria-hidden="true" className="size-4" />}
                        </Button>
                      ))}
                    </span>
                  )}
                </li>
              );
            })}
          </ul>
        </fieldset>
        <p role="status" className="text-sm text-muted-foreground">
          {moved ?? (blocked ? `This browser keeps ${MAX_SAVED_SETS} column sets; delete one to add another.`
            : !named ? "Name the set to save it."
            : !sized ? `Choose ${MIN_COLUMNS} to ${MAX_COLUMNS} columns; ${count} chosen.`
            : `${count} columns.`)}
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="submit" size="sm" disabled={!canSave}>Save</Button>
          {set && (
            <Button type="button" size="sm" variant="outline" onClick={() => onDelete(set.id)}>Delete</Button>
          )}
        </div>
      </form>
    </dialog>
  );
}
