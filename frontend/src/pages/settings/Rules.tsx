import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Navigate, useLocation, useSearchParams } from "react-router-dom";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { TagName } from "../../components/TagLabels";
import { RowMenu } from "../../components/RowMenu";
import { QueryState } from "../../components/QueryState";
import { capitalize } from "../../lib/labels";
import { accountNamesQuery, usePathNames } from "../../lib/names";
import type { TagBrief } from "../../lib/tags";
import { SettingsTabs } from "./Layout";
import { actionWords, predicateWords } from "./ruleSentence";

type RuleState = "draft" | "active" | "disabled" | "archived";

export type Rule = {
  id: string;
  type: string;
  state: RuleState;
  priority: number;
  predicate: string;
  action: string;
  applied_count: number;
  note: string | null;
  /** transfer_link only: how many days apart the pair's legs may post; null otherwise. */
  window_days: number | null;
  /** categorize only: the target account is closed, so the rule files nothing (decision 201). */
  target_closed: boolean;
  /** rename only (decision 518): the name it shows, the tags it adds, or both. */
  payee_name?: string | null;
  tags?: TagBrief[];
  /** transfer_link only (decision 241): the rule as a sentence, and its fields. */
  sentence?: string | null;
  last_applied_at?: string | null;
  pair_account_a?: string | null;
  pair_account_b?: string | null;
  payee_scope_id?: string | null;
  payee_scope?: string | null;
  payee_prefix?: string | null;
  amount_exact?: string | null;
  effective_from?: string | null;
  own_window_days?: number | null;
};

type RuleLink = components["schemas"]["RuleLinkOut"];

/** A rule's state in the words Settings uses (decision 241). */
export const STATE_WORDS: Record<RuleState, string> = {
  active: "Active",
  draft: "Draft",
  disabled: "Paused",
  archived: "Deleted",
};

const STATE_VARIANT: Record<RuleState, "default" | "green" | "amber" | "red"> = {
  active: "green",
  draft: "amber",
  disabled: "default",
  archived: "default",
};

/** GET /rules (read scope), shared with the Settings overview. */
export const rulesQuery = {
  queryKey: ["rules"],
  queryFn: async () => {
    const { data, error } = await api.GET("/rules", {});
    if (error) throw new Error(errorDetail(error));
    return data as Rule[];
  },
};

/** A kind of rule and its card, one per tab (#1488): Categorize,
 * Rename & tag, Transfers, each at its own path under /settings/rules. */
const GROUPS: { type: RuleKind; path: string; title: string; help: string }[] = [
  {
    type: "transfer_link",
    path: "transfers",
    title: "Transfers",
    help: "Pairs of transactions on two of your accounts that Purser links as one transfer, or a split's account line and the bank transaction that matches it. Made when you tick \"Link these automatically from now on\" as you link two transactions.",
  },
  {
    type: "categorize",
    path: "",
    title: "Categorize",
    help: "Transactions a rule files to a category (or marks as a securities trade) as they arrive. In evaluation order: within a kind, the first match wins.",
  },
  {
    type: "rename",
    path: "rename",
    title: "Rename & tag",
    help: "Payees a rule renames, and tags a rule adds, as transactions arrive. The first rule that matches names the payee; every rule that matches adds its tags.",
  },
];

export type RuleKind = "categorize" | "rename" | "transfer_link";

/** The tab a kind of rule lives on: /settings/rules for Categorize. */
const tabPath = (kind: string) => {
  const path = GROUPS.find((g) => g.type === kind)?.path ?? "";
  return `/settings/rules${path ? `/${path}` : ""}`;
};

/** Settings -> Rules' tabs (#1488, D6): Categorize, Rename & tag and Transfers, each
 * label with that kind's live rules (every state but deleted). */
export function RulesTabs() {
  const rules = useQuery(rulesQuery);
  const counts = rules.data
    ? Object.fromEntries(
        GROUPS.map((g) => [g.path, rules.data.filter((r) => r.type === g.type && r.state !== "archived").length]),
      )
    : undefined;
  return <SettingsTabs counts={counts} />;
}

/** The count a refusal asks to confirm ("... would link 3 ..."), if any. */
function confirmCount(message: string): number | null {
  const n = Number(message.match(/would link (\d+)/)?.[1]);
  return Number.isNaN(n) ? null : n;
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/**
 * Settings -> Rules (decision 241): one kind of rule per tab (#1488),
 * Categorize, Rename & tag or Transfers, each today's card for that kind. A
 * draft never executes; a paused rule neither. Activating or editing a
 * transfer rule so it would link pairs now asks to confirm that count, and
 * the confirmed links are made at once. `?rule=<id>` opens that rule's editor
 * (the link's "Adjust..." and "Edit" land here), on the rule's own tab.
 */
export default function Rules({ kind }: { kind: RuleKind }) {
  const qc = useQueryClient();
  const [params, setParams] = useSearchParams();
  const [error, setError] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<{ rule: Rule; count: number } | null>(null);
  const rules = useQuery(rulesQuery);
  const editing = params.get("rule");
  const { search } = useLocation();

  const setState = useMutation({
    mutationFn: async (vars: { id: string; state: RuleState; confirmLinks?: number }) => {
      const { data, error } = await api.POST("/rules/{rule_id}/state", {
        params: { path: { rule_id: vars.id } },
        body: { state: vars.state, confirm_links: vars.confirmLinks ?? null },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    onSuccess: () => {
      setError(null);
      setConfirm(null);
      for (const key of ["rules", "register", "suggestions", "transfer-candidates"])
        qc.invalidateQueries({ queryKey: [key] });
    },
    onError: (e: Error) => setError(e.message),
  });

  /** A transfer rule's activation names the count it would link now; the
   * person confirms it, and it is linked at once. */
  function activate(rule: Rule) {
    setState.mutate(
      { id: rule.id, state: "active" },
      {
        onError: (e: Error) => {
          const count = rule.type === "transfer_link" ? confirmCount(e.message) : null;
          if (count === null) setError(e.message);
          else if (count === 0) setState.mutate({ id: rule.id, state: "active", confirmLinks: 0 });
          else setConfirm({ rule, count });
        },
      },
    );
  }

  if (!rules.data) return <QueryState query={rules} what="rules" />;

  const all = rules.data;
  // A link to a rule opens its own tab, keeping the address's query.
  const linked = editing ? all.find((r) => r.id === editing) : undefined;
  if (linked && linked.type !== kind && GROUPS.some((g) => g.type === linked.type))
    return <Navigate to={`${tabPath(linked.type)}${search}`} replace />;
  const open = (id: string | null) => {
    const next = new URLSearchParams(params);
    if (id) next.set("rule", id);
    else next.delete("rule");
    setParams(next, { replace: true });
  };

  return (
    <div className="space-y-6">
      {error && <ErrorText>{error}</ErrorText>}
      {confirm && (
        <Card>
          <p className="text-sm">
            Activating this rule links {plural(confirm.count, "pair", "pairs")} now, as soon as you confirm (also
            any your matching option would leave as cards). Linking transactions changes no balance, so the balance check
            cannot catch a wrong one; unlink one from the rule's list.
          </p>
          <div className="mt-2 flex gap-2">
            <Button
              size="sm"
              disabled={setState.isPending}
              onClick={() => setState.mutate({ id: confirm.rule.id, state: "active", confirmLinks: confirm.count })}
            >
              Link {plural(confirm.count, "pair", "pairs")} and activate
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setConfirm(null)}>
              Cancel
            </Button>
          </div>
        </Card>
      )}
      {GROUPS.filter((g) => g.type === kind).map((group) => {
        const live = all.filter((r) => r.type === group.type && r.state !== "archived");
        const deleted = all.filter((r) => r.type === group.type && r.state === "archived");
        return (
          <Card key={group.type}>
            <CardTitle>{group.title}</CardTitle>
            <p className="mb-3 text-sm text-muted-foreground">{group.help}</p>
            {live.length === 0 ? (
              <p className="text-sm text-muted-foreground">No rules yet.</p>
            ) : group.type === "transfer_link" ? (
              <ul className="space-y-3">
                {live.map((rule) => (
                  <TransferRuleItem
                    key={rule.id}
                    rule={rule}
                    editing={editing === rule.id}
                    onEdit={() => open(editing === rule.id ? null : rule.id)}
                    onActivate={() => activate(rule)}
                    onSetState={(state) => setState.mutate({ id: rule.id, state })}
                  />
                ))}
              </ul>
            ) : (
              <RuleTable rules={live} onActivate={activate} onSetState={setState.mutate} />
            )}
            {deleted.length > 0 && (
              <details className="mt-3 text-sm">
                <summary className="cursor-pointer text-muted-foreground">
                  Deleted ({deleted.length}): kept so the audit log and the links they made stay readable
                </summary>
                {group.type === "transfer_link" ? (
                  <ul className="mt-2 space-y-1">
                    {deleted.map((rule) => (
                      <li key={rule.id}>{rule.sentence}</li>
                    ))}
                  </ul>
                ) : (
                  <RuleTable rules={deleted} onActivate={activate} onSetState={setState.mutate} />
                )}
              </details>
            )}
          </Card>
        );
      })}
    </div>
  );
}

/** One transfer rule: its sentence, how much it has done, and its links. */
function TransferRuleItem({
  rule,
  editing,
  onEdit,
  onActivate,
  onSetState,
}: {
  rule: Rule;
  editing: boolean;
  onEdit: () => void;
  onActivate: () => void;
  onSetState: (state: RuleState) => void;
}) {
  const [showLinks, setShowLinks] = useState(false);
  return (
    <li className="rounded-md border border-border p-3 text-sm" aria-label={rule.sentence ?? "Transfer rule"}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <p>{rule.sentence}</p>
          <p className="text-xs text-muted-foreground">
            Linked {plural(rule.applied_count, "time", "times")}
            {rule.last_applied_at ? ` · last on ${formatDate(rule.last_applied_at.slice(0, 10))}` : ""}
          </p>
        </div>
        <Badge variant={STATE_VARIANT[rule.state] ?? "default"}>{STATE_WORDS[rule.state]}</Badge>
      </div>
      {/* The rule's own actions in one ⋯ menu (#1498, decision 418); a
          draft's Activate stays a button, the decision it waits for. */}
      <div className="mt-2 flex flex-wrap items-center justify-end gap-2">
        {rule.state === "draft" && (
          <Button size="sm" onClick={onActivate}>
            Activate
          </Button>
        )}
        <RowMenu
          name={rule.sentence ?? "Transfer rule"}
          actions={[
            { key: "edit", label: editing ? "Close the editor" : "Edit…", onSelect: onEdit },
            ...(rule.state === "active"
              ? [{ key: "pause", label: "Pause", onSelect: () => onSetState("disabled") }]
              : rule.state === "disabled"
                ? [{ key: "resume", label: "Resume", onSelect: onActivate }]
                : []),
            { key: "links", label: showLinks ? "Hide its links" : "Show its links", onSelect: () => setShowLinks(!showLinks) },
            {
              key: "delete",
              label: "Delete…",
              destructive: true,
              onSelect: () => {
                if (window.confirm("Delete this rule? It stops linking at once; the links it made stay."))
                  onSetState("archived");
              },
            },
          ]}
        />
      </div>
      {editing && <TransferRuleEditor rule={rule} onDone={onEdit} />}
      {showLinks && <RuleLinks rule={rule} />}
    </li>
  );
}

/** The links a rule made that still stand, newest first, each with Unlink. */
function RuleLinks({ rule }: { rule: Rule }) {
  const qc = useQueryClient();
  const links = useQuery({
    queryKey: ["rules", rule.id, "links"],
    queryFn: async () => {
      const { data, error } = await api.GET("/rules/{rule_id}/links", {
        params: { path: { rule_id: rule.id } },
      });
      if (error) throw new Error(errorDetail(error));
      return data as RuleLink[];
    },
  });
  const unlink = useMutation({
    mutationFn: async (link: RuleLink) => {
      const { error } =
        link.kind === "split" && link.merge_id
          ? await api.DELETE("/merges/{merge_id}", { params: { path: { merge_id: link.merge_id } } })
          : await api.POST("/transactions/{tx_id}/unlink-transfer", {
              params: { path: { tx_id: link.transaction_id ?? "" } },
            });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      for (const key of ["rules", "register", "merges", "transfer-candidates"])
        qc.invalidateQueries({ queryKey: [key] });
    },
  });
  if (!links.data) return <QueryState query={links} what="links" />;
  if (links.data.length === 0)
    return <p className="mt-2 text-xs text-muted-foreground">No link it made stands now.</p>;
  return (
    <Table className="mt-2 text-xs">
      <thead>
        <tr>
          <Th>Date</Th>
          <Th>What</Th>
          <Th className="text-right">Amount</Th>
          <Th />
        </tr>
      </thead>
      <tbody>
        {links.data.map((link) => (
          <tr key={`${link.transaction_id}-${link.merge_id}-${link.linked_at}`}>
            <Td>{link.date ? formatDate(link.date) : ""}</Td>
            <Td>{link.kind === "split" ? "Matched to a split entry" : "Linked as a transfer"}</Td>
            <Td className="text-right tabular-nums">{link.amount ? formatMoney(link.amount) : ""}</Td>
            <Td className="text-right">
              <Button size="sm" variant="ghost" disabled={unlink.isPending} onClick={() => unlink.mutate(link)}>
                {link.kind === "split" ? "Undo match" : "Unlink"}
              </Button>
            </Td>
          </tr>
        ))}
      </tbody>
      {unlink.error && <caption className="caption-bottom">{unlink.error.message}</caption>}
    </Table>
  );
}

type Who = "any" | "payee" | "prefix";

/** The transfer rule editor (decision 241): what decides a match. Saving a
 * change that would link pairs now asks to confirm that count; they are
 * linked at once. */
export function TransferRuleEditor({ rule, onDone }: { rule: Rule; onDone: () => void }) {
  const qc = useQueryClient();
  const accounts = useQuery(accountNamesQuery);
  const real = (accounts.data ?? []).filter((a) => !a.is_virtual);
  const [a, setA] = useState(rule.pair_account_a ?? "");
  const [b, setB] = useState(rule.pair_account_b ?? "");
  const [who, setWho] = useState<Who>(rule.payee_prefix ? "prefix" : rule.payee_scope_id ? "payee" : "any");
  const [prefix, setPrefix] = useState(rule.payee_prefix ?? "");
  const [exact, setExact] = useState(rule.amount_exact ?? "");
  const [days, setDays] = useState(rule.own_window_days == null ? "" : String(rule.own_window_days));
  const [start, setStart] = useState(rule.effective_from ?? "");
  const [count, setCount] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const changes = () => ({
    pair_account_a: a,
    pair_account_b: b,
    payee_scope_id: who === "payee" ? (rule.payee_scope_id ?? null) : null,
    match_field: who === "prefix" ? ("payee" as const) : null,
    match_mode: who === "prefix" ? ("prefix" as const) : null,
    match_text: who === "prefix" ? prefix.trim() || null : null,
    amount_exact: exact.trim() || null,
    window_days: days.trim() === "" ? null : Number(days),
    effective_from: start || null,
  });

  const save = useMutation({
    mutationFn: async (confirmLinks: number | null) => {
      const { error } = await api.PATCH("/rules/{rule_id}", {
        params: { path: { rule_id: rule.id } },
        body: { ...changes(), confirm_links: confirmLinks },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      setError(null);
      setCount(null);
      for (const key of ["rules", "register", "suggestions", "transfer-candidates"])
        qc.invalidateQueries({ queryKey: [key] });
      onDone();
    },
    onError: (e: Error) => {
      const n = confirmCount(e.message);
      if (n === null) setError(e.message);
      else setCount(n);
    },
  });

  const name = usePathNames();
  return (
    <form
      className="mt-3 space-y-3 rounded-md border border-border bg-background p-3 text-sm"
      aria-label="Edit transfer rule"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate(null);
      }}
    >
      <div className="flex flex-wrap gap-3">
        {[
          { label: "One account", value: a, set: setA },
          { label: "The other account", value: b, set: setB },
        ].map((f) => (
          <Label key={f.label} className="flex flex-col gap-1">
            {f.label}
            <select
              className="h-9 rounded-md border border-input bg-background px-2"
              value={f.value}
              onChange={(e) => f.set(e.target.value)}
            >
              {real.map((acc) => (
                <option key={acc.id} value={acc.id}>
                  {acc.name || name(acc.path)}
                </option>
              ))}
            </select>
          </Label>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">Either direction: money from one to the other, or back.</p>
      <fieldset className="space-y-1">
        <legend className="font-medium">Who</legend>
        <label className="flex items-center gap-2">
          <input type="radio" checked={who === "any"} onChange={() => setWho("any")} /> Any payee
        </label>
        {rule.payee_scope_id && (
          <label className="flex items-center gap-2">
            <input type="radio" checked={who === "payee"} onChange={() => setWho("payee")} />
            {`The payee ${rule.payee_scope ?? ""} and its aliases`}
          </label>
        )}
        <label className="flex flex-wrap items-center gap-2">
          <input type="radio" checked={who === "prefix"} onChange={() => setWho("prefix")} /> The payee starts with
          <Input
            aria-label="Payee starts with"
            className="h-8 w-56"
            value={prefix}
            onChange={(e) => {
              setPrefix(e.target.value);
              setWho("prefix");
            }}
          />
        </label>
      </fieldset>
      <div className="flex flex-wrap gap-3">
        <Label className="flex flex-col gap-1">
          Amount (blank: any)
          <Input aria-label="Exact amount" className="h-8 w-32" inputMode="decimal" value={exact} onChange={(e) => setExact(e.target.value)} />
        </Label>
        <Label className="flex flex-col gap-1">
          Days apart, 0 to 14 (blank: your transfer window)
          <Input aria-label="Days apart" className="h-8 w-24" inputMode="numeric" value={days} onChange={(e) => setDays(e.target.value)} />
        </Label>
        <Label className="flex flex-col gap-1">
          Starts on (blank: all history)
          <Input aria-label="Starts on" className="h-8 w-40" type="date" value={start} onChange={(e) => setStart(e.target.value)} />
        </Label>
      </div>
      {count !== null && (
        <div role="alert" className="rounded-md border border-border p-2">
          <p>
            This change links {plural(count, "more pair", "more pairs")} now, as soon as you confirm (also any your
            matching option would leave as cards).
          </p>
          <Button type="button" size="sm" className="mt-2" disabled={save.isPending} onClick={() => save.mutate(count)}>
            Link {plural(count, "pair", "pairs")} and save
          </Button>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={save.isPending || !a || !b}>
          Save
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={onDone}>
          Cancel
        </Button>
      </div>
      {error && <ErrorText>{error}</ErrorText>}
    </form>
  );
}

/** What a rename rule does: the name it gives, the tags it adds, or both. */
function RenameAndTag({ name, tags }: { name?: string | null; tags: TagBrief[] }) {
  return (
    <>
      {name && <p>Rename the payee to "{name}"</p>}
      {tags.length > 0 && (
        <p className="flex flex-wrap gap-x-2">
          Add the {tags.length === 1 ? "tag" : "tags"}
          {tags.map((tag) => (
            <TagName key={tag.id} tag={tag} />
          ))}
        </p>
      )}
    </>
  );
}

function RuleTable({
  rules,
  onActivate,
  onSetState,
}: {
  rules: Rule[];
  onActivate: (rule: Rule) => void;
  onSetState: (vars: { id: string; state: RuleState }) => void;
}) {
  const name = usePathNames();
  return (
    <Table>
      <thead>
        <tr>
          <Th>Priority</Th>
          <Th>When</Th>
          <Th>Then</Th>
          <Th>Applied</Th>
          <Th>State</Th>
          <Th>Actions</Th>
        </tr>
      </thead>
      <tbody>
        {rules.map((rule) => (
          <tr key={rule.id}>
            <Td>{rule.priority}</Td>
            {/* Words with names (#541); the stored form stays one click
                away for matching a rule against an audit row. */}
            <Td>{predicateWords(rule.predicate, name)}</Td>
            <Td>
              {rule.payee_name || rule.tags?.length ? (
                <RenameAndTag name={rule.payee_name} tags={rule.tags ?? []} />
              ) : (
                capitalize(actionWords(rule.action, name))
              )}
              <details className="mt-1 text-xs text-muted-foreground">
                <summary className="cursor-pointer">As stored</summary>
                <code className="block break-all font-mono">
                  {rule.predicate} {rule.action}
                </code>
              </details>
            </Td>
            <Td>{rule.applied_count}</Td>
            <Td>
              <Badge variant={STATE_VARIANT[rule.state] ?? "default"}>{STATE_WORDS[rule.state]}</Badge>
            </Td>
            <Td>
              {/* The rule's own actions in one ⋯ menu (#1498, decision 418);
                  a draft's Activate stays a button, the decision it waits for. */}
              {rule.state !== "archived" && (
                <div className="flex items-center justify-end gap-2">
                  {rule.state === "draft" && (
                    <Button size="sm" onClick={() => onActivate(rule)}>
                      Activate
                    </Button>
                  )}
                  <RowMenu
                    name={predicateWords(rule.predicate, name)}
                    actions={[
                      ...(rule.state === "active"
                        ? [{ key: "pause", label: "Pause", onSelect: () => onSetState({ id: rule.id, state: "disabled" }) }]
                        : rule.state === "disabled"
                          ? [{ key: "resume", label: "Resume", onSelect: () => onActivate(rule) }]
                          : []),
                      {
                        key: "delete",
                        label: "Delete…",
                        destructive: true,
                        onSelect: () => {
                          if (window.confirm("Delete this rule? It stops running immediately."))
                            onSetState({ id: rule.id, state: "archived" });
                        },
                      },
                    ]}
                  />
                </div>
              )}
            </Td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}
