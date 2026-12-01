import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { configQuery } from "../../lib/config";
import { QueryState } from "../../components/QueryState";
import { Button, Card, CardTitle, ErrorText, Label } from "../../components/ui";
import { Saved, selectClass, useSaveConfig, type ConfigOut } from "./saveConfig";

type AskBeforeValue = ConfigOut["values"]["ask_before"];

const CHOICES: { value: AskBeforeValue; label: string }[] = [
  { value: "never", label: "Off: agents make these changes without asking (default)" },
  { value: "when_supported", label: "Ask when the agent's app can; otherwise go ahead" },
  { value: "always", label: "Always ask; refuse the change when the app cannot ask" },
];

function AskBeforeCard({ initial }: { initial: ConfigOut }) {
  const [value, setValue] = useState<AskBeforeValue>(initial.values.ask_before);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const selectId = useId();

  return (
    <Card>
      <CardTitle>Ask me before</CardTitle>
      <p className="mb-2 max-w-prose text-sm text-muted-foreground">
        A confirmation step for four changes an agent can make: closing a hand-valued asset,
        posting a reconciliation adjustment, setting or removing a starting balance, and replacing
        the active budget. When it is on, Purser pauses the change and your agent's app shows you
        the figure and asks yes or no; saying no writes nothing. It also asks which account you
        meant when a name matches more than one.
      </p>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">
        It is off unless you turn it on, and most households leave it off: every change an agent
        makes is in the audit log and can be reversed.
      </p>

      <h4 className="mb-1 text-sm font-medium">It needs an agent app that can ask</h4>
      <p className="mb-2 max-w-prose text-sm text-muted-foreground">
        Purser cannot show you a question itself: the agent's app has to. The MCP feature for this
        is called <strong className="text-foreground">elicitation</strong>, and the setting does
        something only when both of these are true of the app your agent runs in:
      </p>
      <ul className="mb-2 max-w-prose list-disc space-y-1 pl-5 text-sm text-muted-foreground">
        <li>
          it supports elicitation (look for "MCP elicitation" in the app's documentation), and
        </li>
        <li>
          it connects with MCP version 2026-07-28 or later. An older app cannot be asked even if
          it supports elicitation, because the question travels in the reply to the agent's call.
        </li>
      </ul>
      <p className="mb-2 max-w-prose text-sm text-muted-foreground">
        Many apps do neither yet, and an agent that runs with nobody at the keyboard (a scheduled
        job, a background runtime) has no one to ask. For such an app, "Ask when the agent's app
        can" changes nothing: the agent goes ahead. "Always ask" refuses those four changes from
        it, with a message that says where you can make the change yourself.
      </p>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">
        To see which happened, open the call in the{" "}
        <Link to="/settings/audit" className="underline">
          audit log
        </Link>
        : it records whether the question went out, what the app answered, or that the app could
        not ask.
      </p>

      <p className="mb-4 max-w-prose text-sm text-muted-foreground">
        It is a courtesy, not a lock: the answer is whatever the app reports, and Purser cannot
        see who gave it. To limit what an agent can do, give it a read-only token.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor={selectId}>Ask me before these changes</Label>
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

/** Settings -> Agents & API -> Ask me before (#722, decision 151; the last
 * tab, #779): whether Purser asks the person, through the agent's app (MCP
 * elicitation), before a consequential write. Off by default and useful only
 * with an app that can ask, which the card explains, so it sits behind the
 * tabs people use. Admin-only, like every GET/PUT /config section. */
export default function AskBefore() {
  const config = useQuery(configQuery);
  if (!config.data) return <QueryState query={config} what="settings" />;
  return <AskBeforeCard initial={config.data} />;
}
