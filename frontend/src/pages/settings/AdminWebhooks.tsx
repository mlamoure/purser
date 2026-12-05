import { useId, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { useFormatTimestamp } from "../../lib/clock";
import { QueryState } from "../../components/QueryState";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { selectClass } from "./saveConfig";

type Webhook = components["schemas"]["SubscriptionOut"];
type EventTypeCount = components["schemas"]["WebhookEventTypeOut"];
type Delivery = components["schemas"]["DeliveryOut"];
type Kind = "generic" | "openclaw";

const WEBHOOKS_KEY = ["admin-webhooks"];
const EVENT_TYPES_KEY = ["admin-webhook-event-types"];

/** The form's fields, as text the person types. */
type Draft = {
  url: string;
  allEvents: boolean;
  eventTypes: string[];
  account: string;
  category: string;
  minAmount: string;
  maxAmount: string;
  direction: "" | "in" | "out";
  text: string;
  includeCorrections: boolean;
  secret: string;
  removeSecret: boolean;
  headerName: string;
  headerValue: string;
  removeHeader: boolean;
  token: string;
  agentId: string;
  channel: string;
  to: string;
  instruction: string;
};

function draftOf(webhook: Webhook | null, kind: Kind): Draft {
  const f = (webhook?.filters ?? {}) as Record<string, unknown>;
  const o = webhook?.openclaw;
  const types = webhook?.event_types ?? (kind === "openclaw" ? [] : ["*"]);
  return {
    url: webhook?.url ?? "",
    allEvents: types.includes("*"),
    eventTypes: types.filter((t) => t !== "*"),
    account: (f.account as string) ?? "",
    category: (f.category as string) ?? "",
    minAmount: (f.min_amount as string) ?? "",
    maxAmount: (f.max_amount as string) ?? "",
    direction: ((f.direction as string) ?? "") as Draft["direction"],
    text: ((f.text as string[]) ?? []).join(", "),
    includeCorrections: webhook?.include_corrections ?? false,
    secret: "",
    removeSecret: false,
    headerName: webhook?.auth_header_name ?? "Authorization",
    headerValue: "",
    removeHeader: false,
    token: "",
    agentId: o?.agent_id ?? "",
    channel: o?.channel ?? "",
    to: o?.to ?? "",
    instruction: o?.instruction ?? "",
  };
}

/** scheme://host:port of an address, the default port filled in; the
 * address itself when it does not parse. */
export function originOf(url: string): string {
  try {
    const u = new URL(url.trim());
    const port = u.port || (u.protocol === "https:" ? "443" : u.protocol === "http:" ? "80" : "");
    return `${u.protocol}//${u.hostname}:${port}`;
  } catch {
    return url.trim();
  }
}

/** Text terms as the person types them: commas or new lines. */
export function parseTerms(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** The filters object the API takes, or null when none is set. */
export function filtersOf(d: Draft): Record<string, unknown> | null {
  const out: Record<string, unknown> = {};
  if (d.account.trim()) out.account = d.account.trim();
  if (d.category.trim()) out.category = d.category.trim();
  if (d.minAmount.trim()) out.min_amount = d.minAmount.trim();
  if (d.maxAmount.trim()) out.max_amount = d.maxAmount.trim();
  if (d.direction) out.direction = d.direction;
  const terms = parseTerms(d.text);
  if (terms.length) out.text = terms;
  return Object.keys(out).length ? out : null;
}

function filterSummary(w: Webhook): string {
  const f = (w.filters ?? {}) as Record<string, unknown>;
  const parts: string[] = [];
  if (f.account) parts.push(`account ${f.account}`);
  if (f.category) parts.push(`category ${f.category}`);
  if (f.min_amount) parts.push(`at least ${f.min_amount}`);
  if (f.max_amount) parts.push(`at most ${f.max_amount}`);
  if (f.direction) parts.push(f.direction === "in" ? "money in" : "money out");
  if (Array.isArray(f.text) && f.text.length) parts.push(`text: ${f.text.join(", ")}`);
  return parts.join(" · ");
}

/** The event types to choose from, with how often each fired lately. */
function EventTypePicker({
  kind,
  types,
  draft,
  setDraft,
}: {
  kind: Kind;
  types: EventTypeCount[];
  draft: Draft;
  setDraft: (d: Draft) => void;
}) {
  const chosen = new Set(draft.eventTypes);
  const fired = types.filter((t) => chosen.has(t.type)).reduce((n, t) => n + t.last_30_days, 0);
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">Events</legend>
      {kind === "generic" && (
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={draft.allEvents}
            onChange={(e) => setDraft({ ...draft, allEvents: e.target.checked })}
          />
          All events
        </label>
      )}
      {!draft.allEvents && (
        <div className="max-h-48 space-y-1 overflow-y-auto rounded-md border border-border p-2">
          {types.map((t) => (
            <label key={t.type} className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={chosen.has(t.type)}
                onChange={(e) =>
                  setDraft({
                    ...draft,
                    eventTypes: e.target.checked
                      ? [...draft.eventTypes, t.type]
                      : draft.eventTypes.filter((x) => x !== t.type),
                  })
                }
              />
              <span className="font-mono text-xs">{t.type}</span>
              <span className="text-xs text-muted-foreground">
                {t.last_30_days} in 30 days{t.has_facts ? "" : " · no facts to filter on"}
              </span>
            </label>
          ))}
        </div>
      )}
      {kind === "openclaw" && (
        <p className="text-sm text-muted-foreground" role="status">
          {chosen.size === 0
            ? "Choose the events to send. Every event sent starts an agent turn, which your model provider charges for."
            : `These events fired ${fired} ${fired === 1 ? "time" : "times"} in the last 30 days (before filters): each one would have started an agent turn, which your model provider charges for.`}
        </p>
      )}
    </fieldset>
  );
}

function TextField({
  id,
  label,
  value,
  onChange,
  help,
  type = "text",
  placeholder,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (v: string) => void;
  help?: string;
  type?: string;
  placeholder?: string;
}) {
  return (
    <div className="space-y-1">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type={type}
        value={value}
        placeholder={placeholder}
        autoComplete={type === "password" ? "new-password" : "off"}
        aria-describedby={help ? `${id}-help` : undefined}
        onChange={(e) => onChange(e.target.value)}
      />
      {help && (
        <p id={`${id}-help`} className="text-xs text-muted-foreground">
          {help}
        </p>
      )}
    </div>
  );
}

const HTTP_WARNING =
  "A token or header value sent to an http:// address can be read by anyone on the way. Purser takes an http address with one only when it is written as a private IP, localhost, a single-label name, or a name under .local, .internal or .home.arpa; it does not check where the name resolves, so use https unless you know it stays on your network.";

/** Add or edit one webhook. Secrets, header values and the hook token are
 * write-only: the fields start empty, and an empty field keeps what is
 * stored. */
function WebhookForm({
  kind,
  webhook,
  types,
  onDone,
}: {
  kind: Kind;
  webhook: Webhook | null;
  types: EventTypeCount[];
  onDone: () => void;
}) {
  const id = useId();
  const [draft, setDraft] = useState<Draft>(() => draftOf(webhook, kind));
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [reentered, setReentered] = useState(false);
  const set = (patch: Partial<Draft>) => setDraft({ ...draft, ...patch });
  const editing = webhook !== null;
  // What Purser could not read is shown blank: saving would put blanks over
  // it, so the person confirms they entered it again (#1014 review).
  const unreadable = webhook?.unreadable ?? [];
  // A credential given for one host is not sent to another (#1014 review):
  // a new scheme, host or port needs the header value or hook token again.
  const moved = editing && webhook !== null && originOf(draft.url) !== originOf(webhook.url);
  const carriesCredential = kind === "openclaw" || (webhook?.has_auth_header ?? false);
  const credentialAgain =
    kind === "openclaw" ? draft.token !== "" : draft.headerValue !== "" || draft.removeHeader;
  const blocked =
    (unreadable.length > 0 && !reentered) || (moved && carriesCredential && !credentialAgain);

  const submit = async () => {
    setError(null);
    const eventTypes = draft.allEvents && kind === "generic" ? ["*"] : draft.eventTypes;
    const base = {
      url: draft.url.trim(),
      event_types: eventTypes,
      filters: filtersOf(draft),
      include_corrections: draft.includeCorrections,
    };
    const openclaw = {
      ...(draft.token ? { token: draft.token } : {}),
      agent_id: draft.agentId.trim() || null,
      channel: draft.channel.trim() || null,
      to: draft.to.trim() || null,
      instruction: draft.instruction.trim() || null,
    };
    const headerName = draft.headerName.trim() || "Authorization";
    const header = draft.headerValue
      ? { name: headerName, value: draft.headerValue }
      : editing && webhook?.has_auth_header && headerName !== webhook.auth_header_name
        ? { name: headerName } // a new name for the stored value
        : undefined;
    setBusy(true);
    let failed: unknown;
    if (!editing) {
      const body: components["schemas"]["SubscriptionCreate"] =
        kind === "openclaw"
          ? { ...base, kind, openclaw }
          : {
              ...base,
              kind,
              ...(draft.secret ? { secret: draft.secret } : {}),
              ...(header ? { auth_header: header } : {}),
            };
      ({ error: failed } = await api.POST("/webhooks", { body }));
    } else {
      const body: components["schemas"]["WebhookSubscriptionUpdate"] = { ...base };
      if (kind === "openclaw") body.openclaw = openclaw;
      else {
        if (draft.removeSecret) body.secret = null;
        else if (draft.secret) body.secret = draft.secret;
        if (draft.removeHeader) body.auth_header = null;
        else if (header) body.auth_header = header;
      }
      ({ error: failed } = await api.PATCH("/webhooks/{subscription_id}", {
        params: { path: { subscription_id: webhook.id } },
        body,
      }));
    }
    setBusy(false);
    if (failed) {
      setError(errorDetail(failed));
      return;
    }
    onDone();
  };

  const title = editing
    ? `Edit webhook`
    : kind === "openclaw"
      ? "Add a webhook for OpenClaw"
      : "Add a webhook";
  return (
    <form
      aria-label={title}
      className="space-y-4 rounded-md border border-border p-4"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <h4 className="text-sm font-semibold">{title}</h4>
      {kind === "openclaw" ? (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <TextField
            id={`${id}-url`}
            label="Gateway address"
            value={draft.url}
            onChange={(v) => set({ url: v })}
            placeholder="https://openclaw.example.com"
            help="Purser posts to its agent hook, /hooks/agent. Turn hooks on in OpenClaw first."
          />
          <TextField
            id={`${id}-token`}
            label="Hook token"
            type="password"
            value={draft.token}
            onChange={(v) => set({ token: v })}
            help={
              editing
                ? "Stored encrypted and never shown. Leave empty to keep it."
                : "OpenClaw's hooks.token: anyone holding it can start agent turns, so use one for nothing else."
            }
          />
          <TextField
            id={`${id}-agent`}
            label="Agent (optional)"
            value={draft.agentId}
            onChange={(v) => set({ agentId: v })}
            placeholder="my-agent"
          />
          <TextField
            id={`${id}-instruction`}
            label="Instruction (optional)"
            value={draft.instruction}
            onChange={(v) => set({ instruction: v })}
            placeholder="Tell me the amount and date."
          />
          <TextField
            id={`${id}-channel`}
            label="Deliver to channel (optional)"
            value={draft.channel}
            onChange={(v) => set({ channel: v })}
            help="With a recipient: where OpenClaw sends the agent's answer."
          />
          <TextField
            id={`${id}-to`}
            label="Recipient (optional)"
            value={draft.to}
            onChange={(v) => set({ to: v })}
          />
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <TextField
            id={`${id}-url`}
            label="Address"
            value={draft.url}
            onChange={(v) => set({ url: v })}
            placeholder="https://receiver.example.com/hook"
          />
          <div className="space-y-1">
            <TextField
              id={`${id}-secret`}
              label="Signing secret (optional)"
              type="password"
              value={draft.secret}
              onChange={(v) => set({ secret: v, removeSecret: false })}
              help={
                editing && webhook?.has_secret
                  ? "Stored encrypted and never shown. Leave empty to keep it."
                  : "Signs each body (X-Purser-Signature, HMAC-SHA256)."
              }
            />
            {editing && webhook?.has_secret && (
              <label className="flex items-center gap-2 text-xs">
                <input
                  type="checkbox"
                  checked={draft.removeSecret}
                  onChange={(e) => set({ removeSecret: e.target.checked, secret: "" })}
                />
                Remove the secret
              </label>
            )}
          </div>
          <TextField
            id={`${id}-header-name`}
            label="Header name (optional)"
            value={draft.headerName}
            onChange={(v) => set({ headerName: v })}
          />
          <div className="space-y-1">
            <TextField
              id={`${id}-header-value`}
              label="Header value (optional)"
              type="password"
              value={draft.headerValue}
              onChange={(v) => set({ headerValue: v, removeHeader: false })}
              help={
                editing && webhook?.has_auth_header
                  ? "Stored encrypted and never shown. Leave empty to keep it."
                  : "Sent with every delivery, for a receiver that checks a token (Bearer ...)."
              }
            />
            {editing && webhook?.has_auth_header && (
              <label className="flex items-center gap-2 text-xs">
                <input
                  type="checkbox"
                  checked={draft.removeHeader}
                  onChange={(e) => set({ removeHeader: e.target.checked, headerValue: "" })}
                />
                Remove the header
              </label>
            )}
          </div>
        </div>
      )}
      <p className="text-xs text-muted-foreground">{HTTP_WARNING}</p>
      {moved && carriesCredential && (
        <p role="note" className="text-sm text-destructive">
          {kind === "openclaw"
            ? "The address moves to another host: enter the hook token again, so the one given for the old host is not sent to the new one."
            : "The address moves to another host: enter the header value again, or remove the header, so the value given for the old host is not sent to the new one."}
        </p>
      )}
      {unreadable.length > 0 && (
        <label className="flex items-start gap-2 text-sm text-destructive">
          <input
            type="checkbox"
            className="mt-1"
            checked={reentered}
            onChange={(e) => setReentered(e.target.checked)}
          />
          Purser cannot read this webhook's stored {unreadable.join(" and ")}, so the fields show
          blank. I have entered them again, and saving replaces what is stored.
        </label>
      )}
      <EventTypePicker kind={kind} types={types} draft={draft} setDraft={setDraft} />
      <fieldset className="space-y-2">
        <legend className="text-sm font-medium">Only events that match (optional)</legend>
        <p className="text-xs text-muted-foreground">
          Every filter you set must hold. An event that does not carry what a filter looks at is
          not sent: with an amount filter, only events that have an amount are sent.
        </p>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          <TextField
            id={`${id}-account`}
            label="Account"
            value={draft.account}
            onChange={(v) => set({ account: v })}
            placeholder="assets.checking"
          />
          <TextField
            id={`${id}-category`}
            label="Category"
            value={draft.category}
            onChange={(v) => set({ category: v })}
            placeholder="expenses.dining"
          />
          <div className="space-y-1">
            <Label htmlFor={`${id}-direction`}>Direction</Label>
            <select
              id={`${id}-direction`}
              className={selectClass}
              value={draft.direction}
              aria-describedby={`${id}-direction-help`}
              onChange={(e) => set({ direction: e.target.value as Draft["direction"] })}
            >
              <option value="">Either</option>
              <option value="in">Money in</option>
              <option value="out">Money out</option>
            </select>
            <p id={`${id}-direction-help`} className="text-xs text-muted-foreground">
              On the account above when one is set: a transfer into checking is money in for
              checking. A transfer between your own accounts is neither in nor out otherwise.
            </p>
          </div>
          <TextField
            id={`${id}-min`}
            label="At least"
            value={draft.minAmount}
            onChange={(v) => set({ minAmount: v })}
            placeholder="100.00"
          />
          <TextField
            id={`${id}-max`}
            label="At most"
            value={draft.maxAmount}
            onChange={(v) => set({ maxAmount: v })}
          />
          <TextField
            id={`${id}-text`}
            label="Payee or description contains"
            value={draft.text}
            onChange={(v) => set({ text: v })}
            placeholder="refund, payroll"
            help="Any of these, separated by commas."
          />
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={draft.includeCorrections}
            aria-describedby={`${id}-corrections-help`}
            onChange={(e) => set({ includeCorrections: e.target.checked })}
          />
          Also send every correction (each reversal and replacement written when a posted row is
          edited, split, voided or restored, even for rows this webhook was already told about)
        </label>
        <p id={`${id}-corrections-help`} className="text-xs text-muted-foreground">
          Without it, a webhook announces a row once, when it first matches, if the row was first
          posted after the webhook was added and within the last 7 days. So a bank row categorized
          a day later is sent then, marked as a correction; an edit of a row already sent, or old
          history categorized today, is not.
        </p>
      </fieldset>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" disabled={busy || blocked}>
          {editing ? "Save" : "Add"}
        </Button>
        <Button type="button" variant="outline" onClick={onDone}>
          Cancel
        </Button>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </form>
  );
}

function Deliveries({ webhook }: { webhook: Webhook }) {
  const formatTimestamp = useFormatTimestamp();
  const deliveries = useQuery({
    queryKey: [...WEBHOOKS_KEY, webhook.id, "deliveries"],
    queryFn: async () => {
      const { data, error } = await api.GET("/webhooks/{subscription_id}/deliveries", {
        params: { path: { subscription_id: webhook.id } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const status = (d: Delivery) => {
    if (d.skipped_at) return <Badge variant="red">skipped: unreadable</Badge>;
    if (d.status === "delivered") return <Badge variant="green">delivered</Badge>;
    if (d.status === "failed") return <Badge variant="red">failed</Badge>;
    return <Badge variant="amber">{d.attempts ? "retrying" : "waiting"}</Badge>;
  };
  return (
    <QueryState query={deliveries} what="recent deliveries" empty="Nothing sent yet.">
      {(rows) => (
        <Table aria-label={`Recent deliveries to ${webhook.url}`}>
          <thead>
            <tr>
              <Th>Status</Th>
              <Th>Answer</Th>
              <Th>Attempts</Th>
              <Th>Last attempt</Th>
            </tr>
          </thead>
          <tbody>
            {rows.map((d) => (
              <tr key={d.id}>
                <Td>{status(d)}</Td>
                <Td>{d.response_status ?? "none"}</Td>
                <Td>{d.attempts}</Td>
                <Td>{d.last_attempt_at ? formatTimestamp(d.last_attempt_at) : "not yet"}</Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
    </QueryState>
  );
}

function WebhookRow({
  webhook,
  onEdit,
}: {
  webhook: Webhook;
  onEdit: () => void;
}) {
  const qc = useQueryClient();
  const formatTimestamp = useFormatTimestamp();
  const [showLog, setShowLog] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const filters = filterSummary(webhook);

  const test = async () => {
    setError(null);
    setNote(null);
    setBusy(true);
    const { data, error: err } = await api.POST("/webhooks/{subscription_id}/test", {
      params: { path: { subscription_id: webhook.id } },
    });
    setBusy(false);
    if (err || !data) {
      setError(`Could not send a test: ${errorDetail(err)}`);
      return;
    }
    setNote(
      data.response_status !== null && data.response_status !== undefined
        ? `Test sent: the receiver answered ${data.response_status}${data.delivered ? "." : " (not a success)."}`
        : `Test not delivered: ${data.error ?? "no answer"}.`,
    );
  };
  const toggle = async () => {
    setError(null);
    const { error: err } = webhook.active
      ? await api.DELETE("/webhooks/{subscription_id}", {
          params: { path: { subscription_id: webhook.id } },
        })
      : await api.PATCH("/webhooks/{subscription_id}", {
          params: { path: { subscription_id: webhook.id } },
          body: { active: true },
        });
    if (err) {
      setError(errorDetail(err));
      return;
    }
    qc.invalidateQueries({ queryKey: WEBHOOKS_KEY });
  };

  return (
    <li className="space-y-2 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 space-y-1 text-sm">
          <div className="flex flex-wrap items-center gap-2">
            <Badge>{webhook.kind === "openclaw" ? "OpenClaw" : "Webhook"}</Badge>
            {!webhook.active && <Badge variant="amber">off</Badge>}
            <code className="break-all font-mono text-xs">{webhook.url}</code>
          </div>
          <div className="font-mono text-xs text-muted-foreground">
            {webhook.event_types.includes("*") ? "all events" : webhook.event_types.join(", ")}
          </div>
          {filters && <div className="text-xs text-muted-foreground">Only: {filters}</div>}
          <div className="text-xs text-muted-foreground">
            {[
              webhook.has_secret ? "signed" : "not signed",
              webhook.has_auth_header ? `sends ${webhook.auth_header_name}` : null,
              webhook.include_corrections ? "corrections included" : "corrections skipped",
              webhook.openclaw?.agent_id ? `agent ${webhook.openclaw.agent_id}` : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </div>
          {(webhook.unreadable ?? []).length > 0 && (
            <div className="text-xs text-destructive">
              Purser cannot read this webhook's {(webhook.unreadable ?? []).join(" and ")}: nothing is sent
              until you set them again.
            </div>
          )}
          {webhook.failing_since && (
            <div className="text-xs text-destructive">
              Its receiver has not accepted a delivery since{" "}
              {formatTimestamp(webhook.failing_since)}
              {webhook.given_up
                ? `; ${webhook.given_up} ${webhook.given_up === 1 ? "delivery" : "deliveries"} given up`
                : ""}
              .
            </div>
          )}
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" onClick={onEdit} aria-label={`Edit ${webhook.url}`}>
            Edit
          </Button>
          <Button
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => void test()}
            aria-label={`Send a test to ${webhook.url}`}
          >
            Send test
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => setShowLog(!showLog)}
            aria-expanded={showLog}
            aria-label={`Deliveries to ${webhook.url}`}
          >
            Deliveries
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => void toggle()}
            aria-label={`${webhook.active ? "Turn off" : "Turn on"} ${webhook.url}`}
          >
            {webhook.active ? "Turn off" : "Turn on"}
          </Button>
        </div>
      </div>
      {note && (
        <p role="status" className="text-sm">
          {note}
        </p>
      )}
      {error && <ErrorText>{error}</ErrorText>}
      {showLog && <Deliveries webhook={webhook} />}
    </li>
  );
}

/** Settings -> Agents & API -> Events: admin webhooks (#1014). Purser posts
 * the events an admin chose, filtered, to a receiver the admin runs (signed
 * with a secret, optionally with an authorization header) or to an OpenClaw
 * gateway's agent hook. They need no allowed origin: the admin chose the
 * destination. */
export default function AdminWebhooks() {
  const qc = useQueryClient();
  const [editing, setEditing] = useState<{ kind: Kind; webhook: Webhook | null } | null>(null);
  const webhooks = useQuery({
    queryKey: WEBHOOKS_KEY,
    queryFn: async () => {
      const { data, error } = await api.GET("/webhooks");
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const types = useQuery({
    queryKey: EVENT_TYPES_KEY,
    queryFn: async () => {
      const { data, error } = await api.GET("/webhooks/event-types");
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const done = () => {
    setEditing(null);
    qc.invalidateQueries({ queryKey: WEBHOOKS_KEY });
  };

  return (
    <Card>
      <CardTitle>Webhooks</CardTitle>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">
        You choose the events, any filters, and the address to post them to: a program you run,
        or your OpenClaw gateway, which hands each event to an agent. A webhook's body also
        carries the payee and the bank's description.
      </p>
      <QueryState query={webhooks} what="webhooks" empty="No webhooks yet.">
        {(rows) => (
          <ul className="mb-4 space-y-2">
            {rows.map((w) => (
              <WebhookRow
                key={w.id}
                webhook={w}
                onEdit={() => setEditing({ kind: w.kind as Kind, webhook: w })}
              />
            ))}
          </ul>
        )}
      </QueryState>
      {editing ? (
        <WebhookForm
          key={editing.webhook?.id ?? editing.kind}
          kind={editing.kind}
          webhook={editing.webhook}
          types={types.data ?? []}
          onDone={done}
        />
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => setEditing({ kind: "generic", webhook: null })}>Add webhook</Button>
          <Button variant="outline" onClick={() => setEditing({ kind: "openclaw", webhook: null })}>
            Add for OpenClaw
          </Button>
        </div>
      )}
    </Card>
  );
}
