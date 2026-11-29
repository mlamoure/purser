import { useId, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { configQuery } from "../../lib/config";
import { useFormatTimestamp } from "../../lib/clock";
import { QueryState } from "../../components/QueryState";
import { Button, Card, CardTitle, ErrorText, Label, Table, Td, Th } from "../../components/ui";
import { Saved, useSaveConfig } from "./saveConfig";

type Subscription = components["schemas"]["EventSubscriptionOut"];

/** Origins as the admin types them: commas or new lines. */
export function parseOrigins(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** The allowlist of callback origins (#721, decision 150): webhook delivery
 * is off until an admin names one. Polling needs nothing here. */
function CallbackOrigins() {
  const config = useQuery(configQuery);
  return (
    <QueryState query={config} what="the event settings">
      {(data) => {
        const origins = data.values.event_callback_origins ?? [];
        return <OriginsForm key={origins.join(",")} initial={origins} />;
      }}
    </QueryState>
  );
}

function OriginsForm({ initial }: { initial: string[] }) {
  const [text, setText] = useState(initial.join("\n"));
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const save = useSaveConfig((message) => {
    setSaved(false);
    setError(message);
  });
  const id = useId();
  return (
    <div className="space-y-2">
      <Label htmlFor={`${id}-origins`}>Event callback origins</Label>
      <textarea
        id={`${id}-origins`}
        className="min-h-20 w-full rounded-md border border-border bg-card p-2 font-mono text-sm"
        value={text}
        placeholder="https://agent-gateway.example.com"
        onChange={(e) => {
          setText(e.target.value);
          setSaved(false);
        }}
      />
      <p className="text-sm text-muted-foreground">
        Where agents may have Purser send signed event webhooks: exact https origins (scheme,
        host and port), one per line. Empty means webhook delivery is off; an agent can still
        poll for events. Your agent gateway may be on your home network: name it here.
      </p>
      <Button
        disabled={save.isPending}
        onClick={() => {
          setError(null);
          save.mutate(
            { event_callback_origins: parseOrigins(text) },
            { onSuccess: () => setSaved(true) },
          );
        }}
      >
        Save origins
      </Button>
      {error && <ErrorText>{error}</ErrorText>}
      <Saved visible={saved} />
    </div>
  );
}

/** Settings -> Agents & API: the agents' MCP event subscriptions (#721).
 * An admin sees which token subscribed to which event, where it delivers,
 * and can end one. */
export default function EventSubscriptions() {
  const qc = useQueryClient();
  const formatTimestamp = useFormatTimestamp();
  const [error, setError] = useState<string | null>(null);
  const subscriptions = useQuery({
    queryKey: ["event-subscriptions"],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/events/subscriptions");
      if (err) throw new Error(errorDetail(err));
      return data ?? [];
    },
  });

  const end = async (s: Subscription) => {
    const prompt = `End ${s.token_name}'s subscription to ${s.event}? Its receiver is told it ended.`;
    if (!window.confirm(prompt)) return;
    setError(null);
    const { error: err } = await api.DELETE("/events/subscriptions/{subscription_id}", {
      params: { path: { subscription_id: s.id } },
    });
    if (err) {
      setError(`Could not end it: ${errorDetail(err)}`);
      return;
    }
    qc.invalidateQueries({ queryKey: ["event-subscriptions"] });
  };

  return (
    <Card>
      <CardTitle>Event subscriptions</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Agents can subscribe to events (a late bill, a budget line going over, a bank login that
        needs attention) and have Purser send them as signed webhooks. A subscription belongs to
        the token that made it, ends when that token is revoked, and lapses unless the agent
        renews it.
      </p>
      <div className="mb-6">
        <CallbackOrigins />
      </div>
      <QueryState
        query={subscriptions}
        what="event subscriptions"
        empty="No agent is subscribed to events."
      >
        {(rows) => (
            <div className="overflow-x-auto">
              <Table>
                <thead>
                  <tr>
                    <Th>Event</Th>
                    <Th>Token</Th>
                    <Th>Delivers to</Th>
                    <Th>Renew by</Th>
                    <Th>Last delivery</Th>
                    <Th />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((s) => (
                    <tr key={s.id}>
                      <Td>
                        <span className="font-mono text-xs">{s.event}</span>
                        {Object.keys(s.arguments).length > 0 && (
                          <div className="font-mono text-xs text-muted-foreground">
                            {Object.entries(s.arguments)
                              .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(", ") : String(v)}`)
                              .join(" · ")}
                          </div>
                        )}
                      </Td>
                      <Td>{s.token_name}</Td>
                      <Td className="font-mono text-xs">{s.origin}</Td>
                      <Td>{formatTimestamp(s.expires_at)}</Td>
                      <Td>
                        {s.last_delivery_at ? formatTimestamp(s.last_delivery_at) : "none yet"}
                        {s.last_error && (
                          <div className="text-xs text-destructive">failing: {s.last_error}</div>
                        )}
                      </Td>
                      <Td>
                        <Button variant="outline" onClick={() => end(s)}>
                          End
                        </Button>
                      </Td>
                    </tr>
                  ))}
                </tbody>
              </Table>
            </div>
        )}
      </QueryState>
      {error && <ErrorText>{error}</ErrorText>}
    </Card>
  );
}
