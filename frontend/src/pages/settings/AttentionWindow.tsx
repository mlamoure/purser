import { useId, useState } from "react";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { Saved, useSaveConfig, type ConfigOut } from "./saveConfig";

/** A whole number of days in range, or null. */
export function parseDays(text: string, min: number, max: number): number | null {
  const trimmed = text.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const days = Number(trimmed);
  return days >= min && days <= max ? days : null;
}

type DaysField = "attention_uncategorized_days" | "schedule_materialize_days";

/** One setting that is a number of days: a card of Settings -> General. */
function DaysCard({
  initial,
  field,
  heading,
  label,
  help,
  min,
  max,
}: {
  initial: ConfigOut;
  field: DaysField;
  heading: string;
  label: string;
  help: string;
  /** The range PUT /config accepts for the field. */
  min: number;
  max: number;
}) {
  const [text, setText] = useState(String(initial.values[field]));
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const id = useId();
  const days = parseDays(text, min, max);

  return (
    <Card>
      <CardTitle>{heading}</CardTitle>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">{help}</p>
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

/** How far back uncategorized transactions count toward the Needs attention
 * number (#750, decision 154): the menu's count, the Dashboard card's header
 * and the agent's total. The page links to older rows in Transactions. */
export default function AttentionWindowCard({ initial }: { initial: ConfigOut }) {
  return (
    <DaysCard
      initial={initial}
      field="attention_uncategorized_days"
      heading="Needs attention"
      label="Count uncategorized transactions from the last"
      help="How many days back a transaction with no category counts toward the number of things that need your attention, shown in the sidebar and on the Overview. Needs attention lists recent transactions. Find older ones in Transactions."
      min={1}
      max={3650}
    />
  );
}

/** How far ahead scheduled transactions are created (#1674). */
export function ScheduleWindowCard({ initial }: { initial: ConfigOut }) {
  return (
    <DaysCard
      initial={initial}
      field="schedule_materialize_days"
      heading="Scheduled transactions"
      label="Create scheduled transactions for the next"
      help="How far ahead Upcoming lists them. The forecast looks a year ahead whatever this says."
      min={30}
      max={365}
    />
  );
}
