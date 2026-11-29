import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { configQuery } from "../../lib/config";
import { QueryState } from "../../components/QueryState";
import { Button, Card, CardTitle, ErrorText, Label } from "../../components/ui";
import { Saved, selectClass, useSaveConfig, type ConfigOut } from "./saveConfig";

type AskBeforeValue = ConfigOut["values"]["ask_before"];

const CHOICES: { value: AskBeforeValue; label: string }[] = [
  { value: "never", label: "Never: the agent goes ahead (default)" },
  { value: "when_supported", label: "When the app can ask: otherwise the agent goes ahead" },
  { value: "always", label: "Always: refuse when the app cannot ask" },
];

function AskBeforeCard({ initial }: { initial: ConfigOut }) {
  const [value, setValue] = useState<AskBeforeValue>(initial.values.ask_before);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const selectId = useId();

  return (
    <Card>
      <CardTitle>Ask me before</CardTitle>
      <p className="mb-2 text-sm text-muted-foreground">
        Purser can ask you, in your agent's app, before a few writes: closing a hand-valued asset,
        posting a reconciliation adjustment, setting or removing a starting balance, and making
        another budget the active one. It also asks which account you meant when a name matches
        more than one. The question opens in the app's own dialog and is answered by you, not by
        the model; saying no writes nothing.
      </p>
      <p className="mb-2 text-sm text-muted-foreground">
        Not every app can ask. An agent that runs with nobody at the keyboard should not offer to:
        with "When the app can ask" it then goes ahead as before. Whatever you choose, every write
        an agent makes is in the audit log and can be reversed.
      </p>
      <p className="mb-4 text-sm text-muted-foreground">
        This is a courtesy for a well-behaved agent, not a lock. Purser cannot see who answered:
        the answer is whatever the app reports, and the audit log records it that way. A
        compromised agent app, or a script holding the agent's token, can answer yes itself, and a
        token with write access can make the same changes through the REST API without being asked.
        To limit what an agent can do, give it a read-only token.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor={selectId}>Ask me before</Label>
          <select
            id={selectId}
            className={selectClass}
            value={value}
            onChange={(e) => setValue(e.target.value as AskBeforeValue)}
          >
            {CHOICES.map((c) => (
              <option key={c.value} value={c.value}>
                {c.label}
              </option>
            ))}
          </select>
        </div>
        <Button
          disabled={save.isPending}
          onClick={() => {
            setError(null);
            save.mutate({ ask_before: value });
          }}
        >
          Save
        </Button>
      </div>
      <Saved visible={save.isSuccess} />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

/** Settings -> Agents & API -> Ask me before (#722, decision 151): whether
 * Purser asks the person, through the agent's app (MCP elicitation), before
 * a consequential write. Admin-only, like every GET/PUT /config section. */
export default function AskBefore() {
  const config = useQuery(configQuery);
  if (!config.data) return <QueryState query={config} what="settings" />;
  return <AskBeforeCard initial={config.data} />;
}
