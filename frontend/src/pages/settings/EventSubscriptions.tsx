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
type CallbackRequest = components["schemas"]["CallbackRequestOut"];

const REQUESTS_KEY = ["event-callback-requests"];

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
        The addresses Purser may send event webhooks to: your agent platform's receiver, not
        Purser's own address. Allowing a request above adds one here; you can also type them:
        exact https origins (scheme, host and port), one per line. The receiver may be on your
        home network. With none listed Purser sends no webhooks, and an agent still gets every
        event by polling.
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

/** One receiver an agent asked for, with what a person can do about it. */
function RequestRow({
  request,
  busy,
  onAllow,
  onDismiss,
}: {
  request: CallbackRequest;
  busy: boolean;
  onAllow: () => void;
  onDismiss?: () => void;
}) {
  const formatTimestamp = useFormatTimestamp();
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border p-3">
      <div className="min-w-0 space-y-1 text-sm">
        <p>
          <strong>{request.token_name}</strong> asked to have events sent to{" "}
          <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-xs">
            {request.origin}
          </code>
        </p>
        <p className="text-xs text-muted-foreground">
          First asked {formatTimestamp(request.first_asked_at)}
          {request.asks > 1 ? `, ${request.asks} times so far` : ""}.
        </p>
      </div>
      <div className="flex gap-2">
        <Button
          disabled={busy}
          aria-label={`Allow ${request.origin} for ${request.token_name}`}
          onClick={onAllow}
        >
          Allow
        </Button>
        {onDismiss && (
          <Button
            variant="outline"
            disabled={busy}
            aria-label={`Dismiss ${request.origin} for ${request.token_name}`}
            onClick={onDismiss}
          >
            Dismiss
          </Button>
        )}
      </div>
    </li>
  );
}

/** Receivers agents asked for that are not allowed yet (#781, decision 159).
 * An agent that subscribes with a webhook address Purser does not know is
 * refused, and the request is kept here: Allow adds the address to the list
 * below, with no origin to work out or type. Nothing is sent to an address
 * while it waits. Dismissed ones stay out of the way and can still be
 * allowed. */
function CallbackRequests() {
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const requests = useQuery({
    queryKey: REQUESTS_KEY,
    queryFn: async () => {
      const { data, error: err } = await api.GET("/events/callback-requests", {
        params: { query: { include_dismissed: true } },
      });
      if (err) throw new Error(errorDetail(err));
      return data ?? [];
    },
  });

  const act = async (run: () => Promise<{ error?: unknown }>, failed: string) => {
    setError(null);
    setBusy(true);
    const { error: err } = await run();
    setBusy(false);
    if (err) {
      setError(`${failed}: ${errorDetail(err)}`);
      return;
    }
    // The allowed list is part of GET /config, and an allowed request is gone.
    qc.invalidateQueries({ queryKey: REQUESTS_KEY });
    qc.invalidateQueries({ queryKey: configQuery.queryKey });
  };
  const allow = (r: CallbackRequest) =>
    act(
      () =>
        api.POST("/events/callback-requests/{request_id}/approve", {
          params: { path: { request_id: r.id } },
        }),
      "Could not allow it",
    );
  const dismiss = (r: CallbackRequest) =>
    act(
      () =>
        api.DELETE("/events/callback-requests/{request_id}", {
          params: { path: { request_id: r.id } },
        }),
      "Could not dismiss it",
    );

  if (requests.isError) return <QueryState query={requests} what="the receivers agents asked for" />;
  const rows = requests.data ?? [];
  const pending = rows.filter((r) => r.status === "pending");
  const dismissed = rows.filter((r) => r.status !== "pending");
  if (rows.length === 0) return null;

  return (
    <div className="mb-6 space-y-3">
      {pending.length > 0 && (
        <section aria-labelledby="callback-requests-heading" className="space-y-2">
          <h4 id="callback-requests-heading" className="text-sm font-medium">
            Waiting for you
          </h4>
          <p className="max-w-prose text-sm text-muted-foreground">
            An agent asked Purser to send events to an address that is not allowed yet. Allow it
            only if you recognise the address as your agent platform's: events carry amounts,
            dates and account paths. Nothing is sent there until you do, and the agent then
            subscribes again.
          </p>
          <ul className="space-y-2">
            {pending.map((r) => (
              <RequestRow
                key={r.id}
                request={r}
                busy={busy}
                onAllow={() => allow(r)}
                onDismiss={() => dismiss(r)}
              />
            ))}
          </ul>
        </section>
      )}
      {dismissed.length > 0 && (
        <details className="text-sm">
          <summary className="cursor-pointer text-muted-foreground underline">
            Dismissed ({dismissed.length})
          </summary>
          <ul className="mt-2 space-y-2">
            {dismissed.map((r) => (
              <RequestRow key={r.id} request={r} busy={busy} onAllow={() => allow(r)} />
            ))}
          </ul>
        </details>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </div>
  );
}

/** What Purser could not read for one subscription (#757): the row itself
 * (held: nothing is sent, and it ends after a day), and events waiting or
 * skipped because they did not decrypt. Counts only: never a payload. */
function Unreadable({ subscription: s }: { subscription: Subscription }) {
  const formatTimestamp = useFormatTimestamp();
  return (
    <>
      {s.held_since && (
        <div className="max-w-xs text-xs text-destructive">
          Held since {formatTimestamp(s.held_since)}: Purser cannot read this subscription, so
          nothing is sent. It resumes with nothing missed when the agent renews it or every Purser
          process runs with the current key, and ends after 24 hours otherwise.
        </div>
      )}
      {s.events_unreadable > 0 && (
        <div className="text-xs text-muted-foreground">
          {s.events_unreadable === 1
            ? "1 event cannot be read yet: retried for a day."
            : `${s.events_unreadable} events cannot be read yet: retried for a day.`}
        </div>
      )}
      {s.events_skipped > 0 && (
        <div className="text-xs text-destructive">
          {s.events_skipped === 1
            ? "1 event skipped: it could not be read."
            : `${s.events_skipped} events skipped: they could not be read.`}
        </div>
      )}
    </>
  );
}

/** Settings -> Agents & API -> Events: the agents' MCP event subscriptions
 * (#721). An admin sees which token subscribed to which event, where it
 * delivers, and can end one. The card says first that polling works with no
 * setup (#771): the empty list of receivers reads as "events are off"
 * otherwise, and only webhook delivery waits for one. */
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
      <p className="mb-2 max-w-prose text-sm text-muted-foreground">
        Agents can watch for events: a late bill, a budget line going over, a bank login that
        needs attention. There are two ways, and the first needs nothing from you.
      </p>
      <ul className="mb-4 max-w-prose list-disc space-y-1 pl-5 text-sm text-muted-foreground">
        <li>
          <strong className="text-foreground">Polling is on.</strong> Any agent with a token can
          ask Purser what happened since it last asked. Nothing to set up, nothing listed here.
        </li>
        <li>
          <strong className="text-foreground">Webhooks need a receiver you allow.</strong> Purser
          sends each event to an address the agent's platform gives it, and only to the addresses
          listed below. You do not have to find that address: ask your agent to watch for
          something, and the address it asks for appears here with an Allow button. A webhook
          subscription belongs to the token that made it, ends when that token is revoked, and
          lapses unless the agent renews it.
        </li>
      </ul>
      <CallbackRequests />
      <div className="mb-6">
        <CallbackOrigins />
      </div>
      <p className="mb-2 text-sm font-medium">Webhook subscriptions</p>
      <QueryState
        query={subscriptions}
        what="event subscriptions"
        empty="No agent has a webhook subscription. Agents that poll are not listed."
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
                        <Unreadable subscription={s} />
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
