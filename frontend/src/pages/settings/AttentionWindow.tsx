import { useId, useState } from "react";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { Saved, useSaveConfig, type ConfigOut } from "./saveConfig";

/** The range PUT /config accepts for attention_uncategorized_days. */
const MIN_DAYS = 1;
const MAX_DAYS = 3650;

/** A whole number of days in range, or null. */
export function parseDays(text: string, min = MIN_DAYS, max = MAX_DAYS): number | null {
  const trimmed = text.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const days = Number(trimmed);
  return days >= min && days <= max ? days : null;
}

/** How far back uncategorized transactions count toward the Needs attention
 * number (#750, decision 154): the menu's count, the Dashboard card's header
 * and the agent's total. Every row stays listed whatever it says. A card of
 * Settings -> General (#1066). */
export default function AttentionWindowCard({ initial }: { initial: ConfigOut }) {
  return (
    <DaysCard
      initial={initial}
      field="attention_uncategorized_days"
      title="Needs attention"
      label="Count uncategorized transactions from the last"
      min={MIN_DAYS}
      max={MAX_DAYS}
    >
        How many days back a transaction with no category counts toward the number of things that
        need your attention, shown in the sidebar and on the Overview. Older ones stay listed under
        Uncategorized transactions; only the count changes.
    </DaysCard>
  );
}

export function ScheduleWindowCard({ initial }: { initial: ConfigOut }) {
  return (
    <DaysCard
      initial={initial}
      field="schedule_materialize_days"
      title="Scheduled transactions"
      label="Create scheduled transactions for the next"
      min={30}
      max={365}
    >
      Upcoming fills the longer window on the next nightly run. Shortening the window keeps
      existing transactions.
    </DaysCard>
  );
}

function DaysCard({ initial, field, title, label, min, max, children }: {
  initial: ConfigOut;
  field: "attention_uncategorized_days" | "schedule_materialize_days";
  title: string;
  label: string;
  min: number;
  max: number;
  children: string;
}) {
  const [text, setText] = useState(String(initial.values[field]));
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const id = useId();
  const days = parseDays(text, min, max);

  return (
    <Card>
      <CardTitle>{title}</CardTitle>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">{children}</p>
      <Label htmlFor={id}>{label}</Label>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <Input
          id={id}
          className="w-24"
          type="number"
          inputMode="numeric"
          min={min}
          max={max}
          step={1}
          value={text}
          aria-describedby={`${id}-hint`}
          aria-invalid={days === null || undefined}
          onChange={(e) => {
            setText(e.target.value);
            save.reset();
          }}
        />
        <span className="text-sm">days</span>
        <Button
          className="ml-2"
          disabled={save.isPending || days === null}
          onClick={() => {
            setError(null);
            if (days !== null) save.mutate({ [field]: days });
          }}
        >
          Save
        </Button>
      </div>
      <p id={`${id}-hint`} className={days === null ? "mt-2 text-sm text-destructive" : "mt-2 text-xs text-muted-foreground"}>
        {days === null
          ? `Enter a whole number of days from ${min} to ${max}.`
          : `From ${min} to ${max} days.`}
      </p>
      <Saved visible={save.isSuccess} />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}
