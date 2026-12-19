import { useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button, ErrorText, Input } from "../../components/ui";
import { useClock } from "../../lib/clock";
import { formatDate, formatTimestampDay } from "../../lib/dates";

/** Where an award's or a lot's name came from (decision 337): the person,
 * or the capture that recorded it, dated when known. `on` is a day, or an
 * instant shown on the ledger's day. */
export function NamedBy({ source, on }: { source: "capture" | "person" | null | undefined; on?: string | null }) {
  const timeZone = useClock().data?.timezone;
  if (!source) return null;
  const day = on && (on.length === 10 ? formatDate(on) : formatTimestampDay(on, timeZone));
  const text = source === "person"
    ? "named by you"
    : day ? `named by the capture of ${day}` : "named when it was recorded";
  return <span className="text-xs text-muted-foreground">{text}</span>;
}

/** Rename in place: a "Rename" button that opens a one-field form. A blank
 * name clears it. `save` sends the write; the queries the name shows in are
 * refreshed after it. */
export function Rename({ name, what, save }: {
  name: string | null | undefined;
  what: string;
  save: (plan: string | null) => Promise<void>;
}) {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(name ?? "");
  const mutation = useMutation({
    mutationFn: save,
    onSuccess: () => {
      setEditing(false);
      for (const key of ["awards", "lot", "position-lots", "holdings-summary", "holdings-portfolio"]) {
        qc.invalidateQueries({ queryKey: [key] });
      }
    },
  });
  if (!editing) {
    return (
      <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" aria-label={`Rename ${what}`}
        onClick={() => { setText(name ?? ""); mutation.reset(); setEditing(true); }}>
        Rename
      </Button>
    );
  }
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const plan = text.trim();
    mutation.mutate(plan ? plan : null);
  };
  return (
    <form onSubmit={submit} className="flex flex-wrap items-center gap-2">
      <Input aria-label={`Name of the ${what}`} value={text} maxLength={200} autoFocus
        onChange={(e) => setText(e.target.value)} className="h-8 w-56" />
      <Button type="submit" size="sm" disabled={mutation.isPending}>Save</Button>
      <Button type="button" size="sm" variant="outline" onClick={() => setEditing(false)}>Cancel</Button>
      {mutation.error && <ErrorText>{mutation.error.message}</ErrorText>}
    </form>
  );
}
