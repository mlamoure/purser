/* Plaid as a second, optional bank-feed provider (#688): the administrator's
 * own Plaid keys, Purser's estimate of the Items it has used, linking a
 * brokerage through Plaid's Hosted Link, and each linked Item's repair, token
 * rotation and removal. SimpleFIN stays the default feed. Every write here
 * needs an administrator's own browser sign-in, which the web app is; the
 * card is admin-only, so a member session never calls /plaid.
 *
 * The Hosted Link address is a bearer link for one person's bank sign-in:
 * it lives only in component state, never in the query cache. */

import { useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { useFormatTimestamp } from "../../lib/clock";
import { QueryState } from "../../components/QueryState";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import type { components } from "../../api/schema";

type PlaidStatus = components["schemas"]["PlaidStatusOut"];
type PlaidItem = components["schemas"]["PlaidItemOut"];
type PlaidSession = components["schemas"]["PlaidSessionOut"];
type PlaidRemove = components["schemas"]["PlaidRemoveOut"];
type Environment = components["schemas"]["PlaidKeysIn"]["environment"];

/** How often a waiting link is checked: the server asks Plaid on each read. */
export const POLL_MS = 4000;

const PLAID_DASHBOARD = "https://dashboard.plaid.com/";

const ENVIRONMENTS: [Environment, string][] = [
  ["sandbox", "Sandbox"],
  ["production", "Production"],
];

export function environmentName(env: string | null | undefined): string {
  return ENVIRONMENTS.find(([key]) => key === env)?.[1] ?? env ?? "an unknown environment";
}

const selectClass = "h-9 rounded-md border border-border bg-card px-2 text-sm";

/** Drops the Hosted Link address from a session before it reaches the cache. */
const withoutUrl = (s: PlaidSession): PlaidSession => ({ ...s, url: null });

export const plaidQuery = {
  queryKey: ["plaid"],
  queryFn: async (): Promise<PlaidStatus> => {
    const { data, error } = await api.GET("/plaid");
    if (error) throw new Error(errorDetail(error));
    return { ...data!, sessions: data!.sessions.map(withoutUrl) };
  },
};

function useInvalidateFeed() {
  const qc = useQueryClient();
  return () =>
    Promise.all(
      [["connections"], ["inventory"], ["discovered"], plaidQuery.queryKey].map((queryKey) =>
        qc.invalidateQueries({ queryKey }),
      ),
    );
}

type LinkRequest = { purpose: "new"; confirm: true } | { purpose: "repair"; connection_id: string };

/** One Hosted Link session from start to its end: POST /plaid/links, then
 * GET /plaid/links/{id} every few seconds while it waits. On its end the
 * feed's queries refresh. */
export function usePlaidLink() {
  const invalidate = useInvalidateFeed();
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [started, setStarted] = useState<PlaidSession | null>(null);
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const start = useMutation({
    mutationFn: async (body: LinkRequest) => {
      // `confirm` defaults to false on the server; a repair sends none.
      const { data, error: err } = await api.POST("/plaid/links", {
        body: body as components["schemas"]["PlaidLinkIn"],
      });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onMutate: () => setError(null),
    onSuccess: (data) => {
      setUrl(data.url ?? null);
      setStarted(withoutUrl(data));
      setSessionId(data.id);
    },
    onError: (e) => setError(e.message),
  });

  const poll = useQuery({
    queryKey: ["plaid-link", sessionId],
    enabled: !!sessionId,
    gcTime: 0,
    // The session the POST (or a resume) returned is fresh: the first
    // check comes one interval later.
    initialData: started && started.id === sessionId ? started : undefined,
    staleTime: POLL_MS,
    refetchInterval: (q) => (q.state.data && q.state.data.state !== "waiting" ? false : POLL_MS),
    // The person is on Plaid's page in another tab: keep checking, so the
    // link is exchanged while they are there (the server's minute job does
    // it too when this page is closed).
    refetchIntervalInBackground: true,
    queryFn: async () => {
      // A POST: the poll may exchange and store the link (#688 review).
      const { data, error: err } = await api.POST("/plaid/links/{session_id}/poll", {
        params: { path: { session_id: sessionId! } },
      });
      if (err) throw new Error(errorDetail(err));
      if (data!.url) setUrl(data!.url);
      return withoutUrl(data!);
    },
  });

  const session = poll.data ?? null;
  const finished = !!session && session.state !== "waiting";
  const refreshed = useRef<string | null>(null);
  useEffect(() => {
    if (session && finished && refreshed.current !== session.id) {
      refreshed.current = session.id;
      setUrl(null);
      void invalidate();
    }
  }, [session, finished, invalidate]);

  return {
    start: (body: LinkRequest) => start.mutate(body),
    /** Show a session this sign-in started earlier (one still waiting). */
    resume: (s: PlaidSession) => {
      setError(null);
      setUrl(null);
      setStarted(null);
      setSessionId(s.id);
    },
    reset: () => {
      setSessionId(null);
      setStarted(null);
      setUrl(null);
      setError(null);
    },
    starting: start.isPending,
    session,
    url,
    error: error ?? (poll.error ? poll.error.message : null),
  };
}

type PlaidLink = ReturnType<typeof usePlaidLink>;

/** A link's state in words: while it waits, where to sign in and until when;
 * once it ends, what happened. */
export function PlaidLinkStatus({ link }: { link: PlaidLink }) {
  const formatTimestamp = useFormatTimestamp();
  const s = link.session;
  if (!s) return <ErrorText>{link.error}</ErrorText>;
  const name = s.institution ?? "the institution";
  let body: React.ReactNode;
  if (s.state === "waiting") {
    body = (
      <>
        <p>
          {link.url ? (
            <a
              className="font-medium text-primary underline"
              href={link.url}
              target="_blank"
              rel="noopener noreferrer"
            >
              Open Plaid
            </a>
          ) : (
            "Plaid's page is open in the tab that started this link."
          )}{" "}
          You sign in on Plaid&apos;s or your bank&apos;s own page; Purser never sees your password.
        </p>
        <p className="text-muted-foreground">
          The link works until {formatTimestamp(s.expires_at)}. This page checks every few seconds
          and shows the result here.
        </p>
      </>
    );
  } else if (s.state === "linked") {
    body = <p>Linked {name}: its accounts are below, ready to map.</p>;
  } else if (s.state === "repaired") {
    body = <p>Repaired {name}: it syncs again.</p>;
  } else if (s.state === "exited") {
    body = <p>The link was closed before it finished. Nothing was linked.</p>;
  } else if (s.state === "expired") {
    body = <p>The link expired before it finished. Start a new one when you are ready.</p>;
  } else if (s.state === "duplicate") {
    body = <p>{s.institution ?? "This login"} is already linked: use Repair on it instead.</p>;
  } else if (s.state === "failed") {
    body = <p>The link failed{s.outcome ? ` (${s.outcome})` : ""}.</p>;
  } else {
    body = <p>The link ended: {s.state}.</p>;
  }
  return (
    <div role="status" className="mt-3 space-y-1 rounded-md border border-border bg-muted/40 p-3 text-sm">
      {body}
      {s.state !== "waiting" && (
        <Button size="sm" variant="ghost" onClick={link.reset}>
          Dismiss
        </Button>
      )}
      <ErrorText>{link.error}</ErrorText>
    </div>
  );
}

/** Repair a Plaid link (Plaid's update mode, the same Item): the button,
 * then the waiting state and its outcome. */
export function PlaidRepairButton({ connectionId, institution }: { connectionId: string; institution: string }) {
  const link = usePlaidLink();
  return (
    <div>
      {!link.session && (
        <Button
          size="sm"
          variant="outline"
          disabled={link.starting}
          aria-label={`Repair ${institution}`}
          onClick={() => link.start({ purpose: "repair", connection_id: connectionId })}
        >
          Repair
        </Button>
      )}
      <PlaidLinkStatus link={link} />
    </div>
  );
}

function KeysForm({ status }: { status: PlaidStatus }) {
  const qc = useQueryClient();
  const id = useId();
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [environment, setEnvironment] = useState<Environment>(status.environment ?? "sandbox");
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const setStatus = (data: PlaidStatus) =>
    qc.setQueryData(plaidQuery.queryKey, { ...data, sessions: data.sessions.map(withoutUrl) });

  const save = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.PUT("/plaid/keys", {
        body: { client_id: clientId.trim(), secret: secret.trim(), environment },
      });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onMutate: () => {
      setError(null);
      setNote(null);
    },
    onSuccess: (data) => {
      setClientId("");
      setSecret("");
      setStatus(data);
      setNote("Keys saved.");
    },
    onError: (e) => setError(e.message),
  });

  const test = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/plaid/keys/test");
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onMutate: () => {
      setError(null);
      setNote(null);
    },
    onSuccess: (data) =>
      setNote(
        data.ok
          ? `Plaid accepted these keys in ${environmentName(data.environment)}.`
          : `Plaid refused these keys in ${environmentName(data.environment)}${data.error_code ? ` (${data.error_code})` : ""}.`,
      ),
    onError: (e) => setError(e.message),
  });

  const remove = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.DELETE("/plaid/keys");
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onMutate: () => {
      setError(null);
      setNote(null);
    },
    onSuccess: (data) => {
      setStatus(data);
      setNote("Keys removed.");
    },
    onError: (e) => setError(e.message),
  });

  const busy = save.isPending || test.isPending || remove.isPending;
  return (
    <div className="space-y-3">
      <p className="text-sm">
        {status.configured ? (
          <>
            <Badge variant="green">keys saved</Badge> Plaid keys for {environmentName(status.environment)} are
            saved. Purser never shows them again; enter both to replace them.
          </>
        ) : status.client_id_set || status.secret_set ? (
          <>
            <Badge variant="amber">incomplete</Badge> {status.client_id_set ? "A client ID" : "A secret"} is
            saved, but not both.
          </>
        ) : (
          <>No Plaid keys saved.</>
        )}
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor={`${id}-client`}>Client ID</Label>
          <Input
            id={`${id}-client`}
            type="password"
            autoComplete="off"
            value={clientId}
            onChange={(e) => setClientId(e.target.value)}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor={`${id}-secret`}>Secret</Label>
          <Input
            id={`${id}-secret`}
            type="password"
            autoComplete="off"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor={`${id}-env`}>Environment</Label>
          <select
            id={`${id}-env`}
            className={`block ${selectClass}`}
            value={environment}
            onChange={(e) => setEnvironment(e.target.value as Environment)}
          >
            {ENVIRONMENTS.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <Button
          aria-label="Save Plaid keys"
          disabled={busy || !clientId.trim() || !secret.trim()}
          onClick={() => save.mutate()}
        >
          Save
        </Button>
        {status.configured && (
          <Button variant="outline" disabled={busy} onClick={() => test.mutate()}>
            Test these keys
          </Button>
        )}
        {(status.client_id_set || status.secret_set) && status.items.length === 0 && (
          <Button variant="ghost" disabled={busy} onClick={() => remove.mutate()}>
            Remove keys
          </Button>
        )}
      </div>
      {note && (
        <p role="status" className="text-sm text-muted-foreground">
          {note}
        </p>
      )}
      <ErrorText>{error}</ErrorText>
    </div>
  );
}

/** Purser's own count of the Items it created, labelled as the estimate it
 * is. It never says how many are left: only the Plaid Dashboard knows. */
function ItemEstimate({ status }: { status: PlaidStatus }) {
  const { linked, unexchanged } = status.counts;
  return (
    <div className="space-y-1 text-sm text-muted-foreground">
      <p>
        Purser has linked {linked} Plaid {linked === 1 ? "Item" : "Items"} in{" "}
        {environmentName(status.environment)} (an estimate: every link you start can use one of a Trial
        plan&apos;s 10 Items for good, and removing one does not give it back). The{" "}
        <a className="text-primary underline" href={PLAID_DASHBOARD} target="_blank" rel="noopener noreferrer">
          Plaid Dashboard
        </a>{" "}
        has the real count.
      </p>
      {unexchanged > 0 && (
        <p>
          {unexchanged} link {unexchanged === 1 ? "session" : "sessions"} ended without finishing after you
          reached your bank; each may have used an Item.
        </p>
      )}
    </div>
  );
}

/** Linking a new brokerage: a confirmation that names what is already
 * linked (repairing one of those uses no new Item) before anything is
 * created, then the waiting state. */
function NewLink({ status }: { status: PlaidStatus }) {
  const link = usePlaidLink();
  const id = useId();
  const [confirming, setConfirming] = useState(false);
  const [understood, setUnderstood] = useState(false);
  const waiting = status.sessions.find((s) => s.purpose === "new" && s.state === "waiting");

  if (link.session || link.starting)
    return (
      <div>
        {link.starting && (
          <p role="status" className="text-sm text-muted-foreground">
            Starting the link…
          </p>
        )}
        <PlaidLinkStatus link={link} />
      </div>
    );

  if (!confirming)
    return (
      <div className="space-y-2">
        {waiting && (
          <p className="text-sm text-muted-foreground">
            A link you started is still waiting.{" "}
            <Button size="sm" variant="outline" onClick={() => link.resume(waiting)}>
              Show it
            </Button>
          </p>
        )}
        <Button onClick={() => setConfirming(true)}>Link a brokerage through Plaid</Button>
        <ErrorText>{link.error}</ErrorText>
      </div>
    );

  return (
    <section
      aria-label="Before you link"
      className="space-y-3 rounded-md border border-warning/40 bg-warning-soft p-3 text-sm"
    >
      <p className="font-medium">Before you link</p>
      {status.items.length > 0 && (
        <div className="space-y-2">
          <p>Already linked? Repair it instead: linking it again uses another Item.</p>
          <ul className="space-y-2">
            {status.items.map((item) => (
              <li key={item.connection_id} className="flex flex-wrap items-center gap-2">
                <span>{item.institution ?? "Unknown institution"}</span>
                <PlaidRepairButton
                  connectionId={item.connection_id}
                  institution={item.institution ?? "this link"}
                />
              </li>
            ))}
          </ul>
        </div>
      )}
      <p>
        Starting a link can use one of your Plaid Items for good, even if you do not finish it. On a Trial plan,
        removing it later does not give the Item back.
      </p>
      <label htmlFor={`${id}-ok`} className="flex items-center gap-2">
        <input
          id={`${id}-ok`}
          type="checkbox"
          checked={understood}
          onChange={(e) => setUnderstood(e.target.checked)}
        />
        I understand that starting this link can use one Item.
      </label>
      <div className="flex flex-wrap gap-2">
        <Button disabled={!understood} onClick={() => link.start({ purpose: "new", confirm: true })}>
          Start the link
        </Button>
        <Button
          variant="ghost"
          onClick={() => {
            setConfirming(false);
            setUnderstood(false);
          }}
        >
          Cancel
        </Button>
      </div>
      <ErrorText>{link.error}</ErrorText>
    </section>
  );
}

/** One linked Item: what it is and what Plaid bills for it, with Repair,
 * Rotate access token and Remove from Plaid. */
function ItemRow({ item, onRemoved }: { item: PlaidItem; onRemoved: (r: PlaidRemove, name: string) => void }) {
  const invalidate = useInvalidateFeed();
  const id = useId();
  const formatTimestamp = useFormatTimestamp();
  const name = item.institution ?? "Unknown institution";
  const [removing, setRemoving] = useState(false);
  const [sure, setSure] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const rotate = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/plaid/connections/{connection_id}/rotate-token", {
        params: { path: { connection_id: item.connection_id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onMutate: () => {
      setError(null);
      setNote(null);
    },
    onSuccess: () => {
      setNote("A new access token is in place.");
      void invalidate();
    },
    onError: (e) => setError(e.message),
  });

  const remove = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/plaid/connections/{connection_id}/remove", {
        params: { path: { connection_id: item.connection_id } },
        body: { confirm: true },
      });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onMutate: () => setError(null),
    onSuccess: (data) => {
      onRemoved(data, name);
      void invalidate();
    },
    onError: (e) => setError(e.message),
  });

  return (
    <li role="group" aria-label={name} className="space-y-2 rounded-md border border-border p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{name}</span>
        <Badge>{environmentName(item.environment)}</Badge>
        {item.status && item.status !== "active" && <Badge variant="amber">{item.status}</Badge>}
      </div>
      <p className="text-muted-foreground">
        Linked {formatTimestamp(item.linked_at)}. Plaid bills for{" "}
        {item.billed_products.length ? item.billed_products.join(", ") : "nothing on it yet"}.
        {item.consent_expires_at ? ` Consent expires ${formatDate(item.consent_expires_at.slice(0, 10))}.` : ""}
      </p>
      <div className="flex flex-wrap items-start gap-2">
        <PlaidRepairButton connectionId={item.connection_id} institution={name} />
        <Button size="sm" variant="outline" disabled={rotate.isPending} onClick={() => rotate.mutate()}>
          Rotate access token
        </Button>
        {!removing && (
          <Button size="sm" variant="ghost" onClick={() => setRemoving(true)}>
            Remove from Plaid
          </Button>
        )}
      </div>
      {removing && (
        <div
          role="group"
          aria-label={`Remove ${name} from Plaid`}
          className="space-y-2 rounded-md border border-destructive/40 p-3"
        >
          <p>
            On a paid plan, removing is the only way to stop this Item&apos;s Plaid subscription. On a Trial plan
            it does not give the Item back. Its accounts keep their history and stop syncing.
          </p>
          <label htmlFor={`${id}-sure`} className="flex items-center gap-2">
            <input id={`${id}-sure`} type="checkbox" checked={sure} onChange={(e) => setSure(e.target.checked)} />
            Remove {name} from Plaid
          </label>
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="destructive"
              disabled={!sure || remove.isPending}
              onClick={() => remove.mutate()}
            >
              Remove from Plaid
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setRemoving(false);
                setSure(false);
              }}
            >
              Cancel
            </Button>
          </div>
        </div>
      )}
      {note && (
        <p role="status" className="text-muted-foreground">
          {note}
        </p>
      )}
      <ErrorText>{error}</ErrorText>
    </li>
  );
}

/** Settings -> Connections: the Plaid card (admin only). */
export function PlaidCard() {
  const status = useQuery(plaidQuery);
  const [removed, setRemoved] = useState<string | null>(null);
  return (
    <Card role="region" aria-label="Plaid">
      <CardTitle>Plaid</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Optional. Bring your own Plaid keys to link a brokerage through Plaid; SimpleFIN stays your default bank
        feed.
      </p>
      <QueryState query={status} what="the Plaid settings">
        {(data) => (
          <div className="space-y-4">
            <KeysForm status={data} />
            {data.configured && <ItemEstimate status={data} />}
            {removed && (
              <p role="status" className="text-sm text-muted-foreground">
                {removed}
              </p>
            )}
            {data.items.length > 0 && (
              <ul aria-label="Linked through Plaid" className="space-y-2">
                {data.items.map((item) => (
                  <ItemRow
                    key={item.connection_id}
                    item={item}
                    onRemoved={(r, name) =>
                      setRemoved(
                        (r.plaid === "already_gone"
                          ? `Plaid no longer had ${name}; Purser stopped syncing it.`
                          : `Removed ${name} from Plaid.`) +
                          (r.unmapped_accounts.length
                            ? ` These accounts keep their history and no longer sync: ${r.unmapped_accounts.join(", ")}.`
                            : ""),
                      )
                    }
                  />
                ))}
              </ul>
            )}
            {data.configured && <NewLink status={data} />}
          </div>
        )}
      </QueryState>
    </Card>
  );
}
