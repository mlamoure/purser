import { useId, useLayoutEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { useFormatTimestamp } from "../../lib/clock";
import { formatDate } from "../../lib/dates";
import { providerName } from "../../lib/feedProviders";
import { formatMoney, formatNonzeroMoney } from "../../lib/money";
import { Badge, Button, ErrorText, Label } from "../ui";
import { BankFeedHistory, historyChoice, historyWarning } from "./BankFeedHistory";

type Account = components["schemas"]["AccountOut"];
type Feed = components["schemas"]["BankFeedOut"];
type Update = components["schemas"]["AccountUpdate"];
type Flow = "connect" | "disconnect" | "date" | null;
type Change = { kind: "patch"; body: Update } | { kind: "disconnect" }
  | { kind: "connect"; bank: Feed["eligible_accounts"][number]; start: string | null }
  | { kind: "retry"; connection: string };

const states = { connected: "Connected", sync_problem: "Sync problem", manual: "Manual" };
const costs = { total: "Total for all shares", per_share: "Per share", ignore: "Leave unknown" };
const selectClass = "h-9 w-full max-w-md rounded-md border border-border bg-card px-2 text-sm";

export function BankFeedSettings({ account }: { account: Account }) {
  const query = useQuery({
    queryKey: ["bank-feed", account.id],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/bank-feed", {
        params: { path: { account_id: account.id } },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
  });
  if (query.data) return <BankFeedForm account={account} feed={query.data} />;
  return query.error ? (
    <div className="space-y-2">
      <ErrorText>{query.error.message}</ErrorText>
      <Button size="sm" variant="outline" onClick={() => query.refetch()}>Retry</Button>
    </div>
  ) : <p role="status" className="text-sm text-muted-foreground">Loading bank feed…</p>;
}

function BankFeedForm({ account, feed }: { account: Account; feed: Feed }) {
  const id = useId();
  const qc = useQueryClient();
  const formatTimestamp = useFormatTimestamp();
  const [flow, setFlow] = useState<Flow>(null);
  const [bankIndex, setBankIndex] = useState("");
  const [history, setHistory] = useState(() => historyChoice(feed.feed_start));
  const [draft, setDraft] = useState<{ invert?: boolean; cost?: keyof typeof costs }>({});
  const [notice, setNotice] = useState("");
  const flowHeading = useRef<HTMLHeadingElement>(null);
  const connectionHeading = useRef<HTMLHeadingElement>(null);
  const trigger = useRef<HTMLElement | null>(null);
  const bankPicker = useRef<HTMLSelectElement>(null);
  const invert = draft.invert ?? feed.feed_invert;
  const cost = draft.cost ?? feed.feed_cost_basis;
  const candidates = feed.eligible_accounts;
  const bank = bankIndex ? candidates.find((item) => bankKey(item) === bankIndex) : undefined;
  const path = { account_id: account.id };
  const startingDay = history.mode === "specific" ? history.date : null;

  const save = useMutation({
    mutationFn: async (change: Change) => {
      let result;
      switch (change.kind) {
        case "patch":
          result = await api.PATCH("/accounts/{account_id}", { params: { path }, body: change.body });
          break;
        case "disconnect":
          result = await api.POST("/accounts/{account_id}/bank-feed/disconnect", {
            params: { path }, body: { confirm: true },
          });
          break;
        case "connect":
          result = await api.POST("/connections/{connection_id}/map", {
            params: { path: { connection_id: change.bank.connection_id } },
            body: {
              account_id: account.id,
              external_id: change.bank.external_id,
              starting_balance: false,
              ...(change.start ? { feed_start: change.start } : { use_available_history: true }),
            },
          });
          break;
        case "retry":
          result = await api.POST("/connections/{connection_id}/sync", {
            params: { path: { connection_id: change.connection } },
          });
          break;
      }
      if (result.error) throw new Error(errorDetail(result.error));
    },
    onSuccess: async (_data, change) => {
      await qc.invalidateQueries();
      if (change.kind === "patch" && !("feed_start" in change.body)) setDraft({});
      setNotice({
        patch: "Bank feed settings saved.",
        disconnect: "Account disconnected.",
        connect: "Bank account verified and connected.",
        retry: "Bank update finished.",
      }[change.kind]);
      setFlow(null);
      if (trigger.current?.isConnected) trigger.current.focus();
      else connectionHeading.current?.focus();
    },
  });

  useLayoutEffect(() => {
    if (flow) flowHeading.current?.focus();
  }, [flow]);

  function open(next: Flow, source: HTMLElement) {
    save.reset();
    setNotice("");
    trigger.current = source;
    if (next === "connect") {
      setBankIndex("");
      setHistory(historyChoice(feed.proposed_feed_start ?? feed.feed_start));
    }
    if (next === "date") setHistory(historyChoice(feed.feed_start));
    setFlow(next);
  }

  function cancel() {
    setFlow(null);
    save.reset();
    trigger.current?.focus();
  }

  const retryConnection = feed.connection_id;
  const resolve = feed.recovery === "retry" && retryConnection ? (
    <Button size="sm" variant="outline" disabled={save.isPending}
      onClick={() => save.mutate({ kind: "retry", connection: retryConnection })}>Resolve sync problem</Button>
  ) : feed.recovery === "relink" ? (
    <Button size="sm" variant="outline" disabled={save.isPending} onClick={(e) => open("connect", e.currentTarget)}>Resolve sync problem</Button>
  ) : feed.recovery === "simplefin_bridge" ? (
    <a className="text-sm font-medium text-primary underline" href="https://bridge.simplefin.org/"
      target="_blank" rel="noreferrer">Resolve sync problem</a>
  ) : (
    <Link className="text-sm font-medium text-primary underline" to="/settings/connections">Resolve sync problem</Link>
  );

  return (
    <div id="feed-settings" className="space-y-5">
      <section aria-labelledby={`${id}-connection`} className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 ref={connectionHeading} tabIndex={-1} id={`${id}-connection`} className="font-semibold">Connection</h3>
          <Badge>{states[feed.state]}</Badge>
        </div>
        {feed.provider && (
          <dl className="grid gap-2 text-sm sm:grid-cols-2 lg:grid-cols-4">
            <SummaryTerm label="Provider" value={providerName(feed.provider)} />
            <SummaryTerm label="Institution" value={feed.institution ?? "—"} />
            <SummaryTerm label="Account" value={feed.account_name ?? "—"} />
            <SummaryTerm label="Last successful update" value={formatTimestamp(feed.last_success_at)} />
          </dl>
        )}
        {feed.message && <p className="text-sm">{feed.message}</p>}
        <div className="flex flex-wrap items-center gap-2">
          {feed.state === "sync_problem" && feed.can_manage && resolve}
          {feed.can_manage && (
            <>
              <Button size="sm" variant="outline" disabled={save.isPending} onClick={(e) => open("connect", e.currentTarget)}>
                {feed.state === "manual" ? "Connect to a bank" : "Change bank account"}
              </Button>
              {feed.state !== "manual" && (
                <Button size="sm" variant="ghost" disabled={save.isPending} onClick={(e) => open("disconnect", e.currentTarget)}>
                  Disconnect this account
                </Button>
              )}
            </>
          )}
        </div>
      </section>

      {flow && (
        <form className="space-y-3 rounded-md border border-border bg-muted/30 p-3"
          aria-labelledby={`${id}-flow`} onSubmit={(e) => {
            e.preventDefault();
            if (flow === "disconnect") save.mutate({ kind: "disconnect" });
            if (flow === "date") save.mutate({ kind: "patch", body: { feed_start: startingDay } });
            if (flow === "connect" && bank) save.mutate({ kind: "connect", bank, start: startingDay });
          }}>
          <h3 ref={flowHeading} tabIndex={-1} id={`${id}-flow`} className="font-semibold">
            {flow === "disconnect" ? "Disconnect this account?" : flow === "date" ? "Change start date" : `Connect ${account.name}`}
          </h3>
          {flow === "disconnect" ? (
            <p className="text-sm">Stop bank updates for this account? Your register, recorded balances and other bank links will be kept.</p>
          ) : (
            <>
              {flow === "connect" && (
                <div className="space-y-1">
                  <Label htmlFor={`${id}-bank`}>Bank account for {account.name}</Label>
                  <select ref={bankPicker} id={`${id}-bank`} value={bankIndex} className={selectClass}
                    disabled={save.isPending} required onChange={(e) => {
                      setBankIndex(e.target.value);
                      save.reset();
                    }}>
                    <option value="">Choose an account…</option>
                    {candidates.map((item) => (
                      <option key={bankKey(item)} value={bankKey(item)}>
                        {[providerName(item.provider), item.institution, item.name, item.mask].filter(Boolean).join(" · ")}
                      </option>
                    ))}
                  </select>
                  <p className="text-sm text-muted-foreground">
                    <Link className="text-primary underline" to="/settings/connections">Set up or repair a provider in Connections</Link>
                  </p>
                </div>
              )}
              <BankFeedHistory value={history} onChange={setHistory} disabled={save.isPending} />
              <p className="text-sm text-muted-foreground">
                {flow === "date"
                  ? "An earlier date can bring in older transactions. A later date can leave a gap. Existing entries are kept. Pending entries dated before the new start date may need manual review."
                  : historyWarning}
              </p>
            </>
          )}
          {save.error && <ErrorText>{save.error.message}</ErrorText>}
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" disabled={save.isPending || (flow === "connect" && !bank)}
              variant={flow === "disconnect" ? "destructive" : "default"}>
              {save.isPending ? (flow === "connect" ? "Verifying…" : "Saving…") : save.error ? "Retry"
                : flow === "disconnect" ? "Disconnect this account" : flow === "date" ? "Confirm start date" : "Verify and connect"}
            </Button>
            {flow === "connect" && save.error && (
              <Button type="button" size="sm" variant="outline" onClick={() => bankPicker.current?.focus()}>
                Choose another account
              </Button>
            )}
            <Button type="button" size="sm" variant="ghost" disabled={save.isPending} onClick={cancel}>Cancel</Button>
          </div>
        </form>
      )}

      {feed.state !== "manual" && (
        <>
          <form className="space-y-4 border-t border-border pt-4" onSubmit={(e) => {
            e.preventDefault();
            save.mutate({
              kind: "patch",
              body: {
                ...(draft.invert !== undefined ? { feed_invert: draft.invert } : {}),
                ...(draft.cost !== undefined ? { feed_cost_basis: draft.cost } : {}),
              },
            });
          }}>
            <fieldset disabled={!feed.can_manage || save.isPending || !!flow} className="space-y-2 text-sm">
              <legend className="mb-2 font-semibold">Transaction amounts</legend>
              {[false, true].map((reverse) => (
                <label className="flex items-center gap-2" key={String(reverse)}>
                  <input type="radio" name={`${id}-sign`} checked={invert === reverse}
                    onChange={() => setDraft({ ...draft, invert: reverse })} />
                  {reverse ? "Reverse amounts" : "Keep bank amounts"}
                </label>
              ))}
            </fieldset>
            <p className="text-sm text-muted-foreground">This applies to future imports. Existing entries keep their amounts.</p>
            <p className="text-sm">
              {feed.amount_preview.illustration && <span className="font-medium">Illustration. </span>}
              Bank {signed(feed.amount_preview.bank_amount, feed.amount_preview.currency)} → Register{" "}
              {signed(invert ? feed.amount_preview.reverse_amount : feed.amount_preview.keep_amount, feed.amount_preview.currency)}
            </p>
            {feed.cost_basis_preview && cost && (
              <CostBasis preview={feed.cost_basis_preview} cost={cost}
                editable={feed.can_manage && !save.isPending && !flow}
                onChange={(value) => setDraft({ ...draft, cost: value })} />
            )}
            {feed.can_manage && (draft.invert !== undefined || draft.cost !== undefined) && (
              <div className="flex gap-2">
                <Button type="submit" size="sm" disabled={save.isPending || !!flow}>Save</Button>
                <Button type="button" size="sm" variant="outline" disabled={save.isPending || !!flow} onClick={() => {
                  setDraft({});
                  save.reset();
                }}>Cancel</Button>
              </div>
            )}
          </form>
          <details className="space-y-2 border-t border-border pt-3">
            <summary className="cursor-pointer text-sm font-semibold">Advanced</summary>
            <dl><SummaryTerm label="Start date" value={feed.feed_start ? formatDate(feed.feed_start) : "Available history"} /></dl>
            {feed.can_manage && (
              <Button size="sm" variant="outline" onClick={(e) => open("date", e.currentTarget)}>Change start date</Button>
            )}
          </details>
        </>
      )}
      {!flow && save.error && <ErrorText>{save.error.message}</ErrorText>}
      {notice && <p role="status" className="text-sm">{notice}</p>}
    </div>
  );
}

function bankKey(bank: Feed["eligible_accounts"][number]) {
  return JSON.stringify([bank.connection_id, bank.external_id]);
}

function SummaryTerm({ label, value }: { label: string; value: string }) {
  return <div className="min-w-0 text-sm"><dt className="text-muted-foreground">{label}</dt><dd className="break-words font-medium">{value}</dd></div>;
}

function signed(amount: string, currency: string) {
  return formatNonzeroMoney(amount, currency, "always");
}

function CostBasis({ preview, cost, editable, onChange }: {
  preview: NonNullable<Feed["cost_basis_preview"]>;
  cost: keyof typeof costs;
  editable: boolean;
  onChange: (value: keyof typeof costs) => void;
}) {
  const value = cost === "total" ? preview.total_cost : cost === "per_share" ? preview.per_share_cost : null;
  const gain = cost === "total" ? preview.total_gain : cost === "per_share" ? preview.per_share_gain : null;
  const amount = (value: string | null) => value === null ? "Unknown" : formatMoney(value, { currency: preview.currency });
  return (
    <section className="space-y-2 text-sm">
      <h3 className="font-semibold">Cost basis</h3>
      <p className="max-w-prose text-muted-foreground">
        Cost basis is what you paid. Purser first uses the provider&apos;s price and quantity to interpret the cost.
        When the reported cost is ambiguous, choose how to read it. This applies from the next sync.
      </p>
      <label className="block space-y-1">
        <span>Ambiguous costs</span>
        <select className={selectClass} value={cost} disabled={!editable}
          onChange={(e) => onChange(e.target.value as keyof typeof costs)}>
          {Object.entries(costs).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
        </select>
      </label>
      <p>
        {preview.illustration && <span className="font-medium">Illustration. </span>}
        {preview.shares} shares and a reported {amount(preview.reported_cost)} →
        {" "}{amount(value)} cost basis · {gain === null ? "Unknown" : signed(gain, preview.currency)} gain or loss
      </p>
      <details>
        <summary className="cursor-pointer">When the provider gives only a purchase price</summary>
        <p className="mt-1 text-muted-foreground">
          If the provider sends only a purchase price, Purser multiplies it by the number of shares unless you choose Leave unknown.
        </p>
      </details>
    </section>
  );
}
