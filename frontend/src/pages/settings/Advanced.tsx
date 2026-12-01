import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { configQuery } from "../../lib/config";
import { QueryState } from "../../components/QueryState";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { Saved, useSaveConfig, type ConfigOut } from "./saveConfig";

/** The range PUT /config accepts for attention_uncategorized_days. */
const MIN_DAYS = 1;
const MAX_DAYS = 3650;

/** A whole number of days in range, or null. */
export function parseDays(text: string): number | null {
  const trimmed = text.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const days = Number(trimmed);
  return days >= MIN_DAYS && days <= MAX_DAYS ? days : null;
}

/** How far back uncategorized transactions count toward the Needs attention
 * number (#750, decision 154): the menu's count, the Dashboard card's header
 * and the agent's total. Every row stays listed whatever it says. */
function AttentionWindowCard({ initial }: { initial: ConfigOut }) {
  const [text, setText] = useState(String(initial.values.attention_uncategorized_days));
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const id = useId();
  const days = parseDays(text);

  return (
    <Card>
      <CardTitle>Needs attention</CardTitle>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">
        How many days back a transaction with no category counts toward the number of things that
        need your attention, shown in the sidebar and on the Overview. Older ones stay listed under
        Uncategorized transactions; only the count changes.
      </p>
      <Label htmlFor={id}>Count uncategorized transactions from the last</Label>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <Input
          id={id}
          className="w-24"
          type="number"
          inputMode="numeric"
          min={MIN_DAYS}
          max={MAX_DAYS}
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
            if (days !== null) save.mutate({ attention_uncategorized_days: days });
          }}
        >
          Save
        </Button>
      </div>
      <p id={`${id}-hint`} className={days === null ? "mt-2 text-sm text-destructive" : "mt-2 text-xs text-muted-foreground"}>
        {days === null
          ? `Enter a whole number of days from ${MIN_DAYS} to ${MAX_DAYS}.`
          : `From ${MIN_DAYS} to ${MAX_DAYS} days.`}
      </p>
      <Saved visible={save.isSuccess} />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

/** Settings -> Advanced (#750): options most households never need to
 * change, one card each. Admin-only, like every GET/PUT /config section. */
export default function Advanced() {
  const config = useQuery(configQuery);
  if (!config.data) return <QueryState query={config} what="settings" />;

  return (
    <div className="space-y-6">
      <p className="max-w-prose text-sm text-muted-foreground">
        Options most households leave as they are.
      </p>
      <AttentionWindowCard initial={config.data} />
    </div>
  );
}
