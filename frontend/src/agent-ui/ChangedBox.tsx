import { useId, useState } from "react";
import type { components } from "../api/schema";
import { useFormatTimestamp } from "../lib/clock";
import { AgentChip } from "./AgentChip";
import type { ThreadEntry, ThreadChanges } from "./panelClient";

type AuditRecord = components["schemas"]["Record"];
type JsonValue = components["schemas"]["JsonValue"];

function fieldName(field: string) {
  const name = field.replaceAll("_", " ");
  return name.charAt(0).toUpperCase() + name.slice(1);
}

function Value({ value }: { value: JsonValue | undefined }) {
  if (value == null || value === "") return <span className="text-muted-foreground">—</span>;
  if (Array.isArray(value)) {
    if (!value.length) return <span className="text-muted-foreground">None</span>;
    return <ul className="space-y-1">{value.map((item, index) => <li key={index}><Value value={item} /></li>)}</ul>;
  }
  if (typeof value === "object") {
    return <dl className="space-y-0.5">
      {Object.entries(value).map(([key, child]) => (
        <div key={key}>
          <dt className="inline font-medium">{fieldName(key)} </dt>
          <dd className="inline"><Value value={child} /></dd>
        </div>
      ))}
    </dl>;
  }
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return <span className="whitespace-pre-wrap">{String(value)}</span>;
}

function Fields({ before, after, compact }: Pick<AuditRecord, "before" | "after"> & { compact?: boolean }) {
  const keys = [...new Set([...Object.keys(before ?? {}), ...Object.keys(after ?? {})])].filter(
    (key) => JSON.stringify(before?.[key]) !== JSON.stringify(after?.[key]),
  );
  if (!keys.length) return null;
  if (compact) return (
    <dl className="space-y-0.5 text-xs">
      {keys.map((key) => (
        <div key={key} className="grid grid-cols-[minmax(4rem,1fr)_3fr] gap-2">
          <dt className="text-muted-foreground">{fieldName(key)}</dt>
          <dd className="min-w-0">
            <del className="text-muted-foreground"><Value value={before?.[key]} /></del>
            {" → "}<Value value={after?.[key]} />
          </dd>
        </div>
      ))}
    </dl>
  );
  return (
    <table className="w-full table-fixed text-left text-xs">
      <thead className="text-muted-foreground">
        <tr><th scope="col">Field</th><th scope="col">Before</th><th scope="col">After</th></tr>
      </thead>
      <tbody>{keys.map((key) => (
        <tr key={key} className="align-top">
          <th scope="row" className="py-1 pr-2 font-medium">{fieldName(key)}</th>
          <td className="py-1 pr-2"><Value value={before?.[key]} /></td>
          <td className="py-1"><Value value={after?.[key]} /></td>
        </tr>
      ))}</tbody>
    </table>
  );
}

const undoLabels: Record<string, string> = {
  update_transaction: "To undo, edit the transaction back to its previous values.",
  set_tags: "To undo, change the transaction's tags back to the previous ones.",
  void_transaction: "To undo, void or restore the transaction from its row.",
  unsplit_transaction: "To undo, open the split and unsplit the transaction.",
  reverse_value_change: "To undo, reverse the value change from its row.",
  reverse_position_event: "To undo, reverse the position event from the holding.",
  save_budget: "To undo, restore the previous targets from the budget.",
};

const nouns: Record<string, [string, string]> = {
  transaction: ["transaction", "transactions"],
  account: ["account", "accounts"],
  schedule: ["schedule", "schedules"],
  budget: ["budget", "budgets"],
  category: ["category", "categories"],
  rule: ["rule", "rules"],
  holding: ["holding", "holdings"],
  asset: ["asset", "assets"],
  lot: ["lot", "lots"],
  payee: ["payee", "payees"],
  tag: ["tag", "tags"],
  position_event: ["position event", "position events"],
  match: ["match", "matches"],
  merge: ["link", "links"],
};

function entityKey(kind: string, id: string) {
  return kind + "/" + id;
}

const recordKey = (record: AuditRecord) => record.entity_id
  ? entityKey(record.entity_type, record.entity_id) : record.audit_id;

export function AnswerChanges({ entry, changes, name }: { entry: ThreadEntry; changes: ThreadChanges; name: string }) {
  const record = changes.record.filter((item) => item.answer_id === entry.id);
  const reported = changes.reported.filter((item) => item.answer_id === entry.id);
  const linksInBox = new Set([
    ...record.map(recordKey),
    ...reported.map((item) => entityKey(item.kind, item.id)),
  ]);
  const refs = entry.refs.filter((ref) => !linksInBox.has(entityKey(ref.kind, ref.id)));
  return (
    <>
      <ChangedBox name={name} record={record} reported={reported}
        count={changes.answer_changed[entry.id]} overlap={changes.overlap_answers.includes(entry.id)}
        changeRequest={entry.mode === "change"} />
      <AnswerLinks refs={refs} />
    </>
  );
}

export function AnswerLinks({ refs }: { refs: ThreadEntry["refs"] }) {
  if (!refs.length) return null;
  return <div className="flex flex-wrap gap-1.5">{refs.map((ref, index) => (
    <AgentChip key={entityKey(ref.kind, ref.id) + "/" + index} target={ref} label={ref.label} />
  ))}</div>;
}

type Records = { record: ThreadChanges["record"]; reported: ThreadChanges["reported"]; name: string; overlap: boolean };

function ChangedBox({ record, reported, name, count, overlap, changeRequest }: Records & {
  count: number | undefined;
  changeRequest: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  if (count === undefined) return null;
  if (count === 0 && reported.length === 0) {
    return changeRequest ? <p className="rounded-md border border-agent-border bg-agent-soft p-2 text-sm font-medium text-agent">Changed nothing</p> : null;
  }

  const groups = new Map<string, AuditRecord[]>();
  for (const row of record) {
    const key = recordKey(row);
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
  }
  const kinds = new Set(record.map((row) => row.entity_type));
  const onlyKind = kinds.size === 1 ? record[0]?.entity_type : undefined;
  const noun = (onlyKind ? nouns[onlyKind] : undefined)?.[count === 1 ? 0 : 1] ?? (count === 1 ? "item" : "items");
  const headline = count ? `Changed ${count} ${noun}` : `${name} reported ${reported.length} changes`;
  const reportedByEntity = new Map(reported.map((item) => [entityKey(item.kind, item.id), item]));
  return (
    <section aria-label={headline} className="rounded-md border border-agent-border bg-agent-soft p-2.5 text-sm">
      <div className="flex items-center justify-between gap-2 font-semibold text-agent">
        <span>{headline}</span>
        <button type="button" aria-expanded={expanded} aria-controls={detailsId}
          className="rounded hover:underline focus-visible:ring-2 focus-visible:ring-agent" onClick={() => setExpanded(!expanded)}>
          Details <span aria-hidden="true" className={expanded ? "inline-block rotate-90" : undefined}>›</span>
        </button>
      </div>
      {record.length > 0 && <ul className="mt-2 divide-y divide-agent-border border-t border-agent-border">
        {[...groups].slice(0, 5).map(([key, rows]) => {
          const item = rows[0];
          const report = reportedByEntity.get(key);
          return <li key={key} className="space-y-1 pt-1.5 pb-1">
            <p className="font-medium">
              {report?.label ?? item.label ?? fieldName(item.entity_type)}
              {!report && item.entity_id && <span className="ml-2 text-xs font-normal text-muted-foreground">not reported</span>}
            </p>
            {rows.map((row) => <Fields key={row.audit_id} before={row.before} after={row.after} compact />)}
          </li>;
        })}
      </ul>}
      {count > 5 && <p className="mt-1 text-xs text-muted-foreground">and {count - 5} more</p>}
      <div id={detailsId} hidden={!expanded} className="mt-2">
        {expanded && <ChangedDetails record={record} reported={reported} name={name} overlap={overlap} />}
      </div>
    </section>
  );
}

function ChangedDetails({ record, reported, overlap, name }: Records) {
  const timestamp = useFormatTimestamp();
  const reportedByEntity = new Map(reported.map((item) => [entityKey(item.kind, item.id), item]));
  return (
    <div className="space-y-4 rounded-md border border-agent-border bg-background p-3 break-words">
      <div>
        <h3 className="font-semibold">What {name} reported</h3>
        {!reported.length && <p className="text-muted-foreground">No changes reported.</p>}
        <ul className="space-y-2">
          {reported.map(({ kind, ...item }, index) => (
            <li key={item.answer_id + kind + item.id + index} className="space-y-1">
              {item.not_found ? (
                <span className="text-xs font-medium text-muted-foreground">{fieldName(kind)} · {item.id} · not found</span>
              ) : kind === "payee" ? (
                <span className="text-xs font-medium">{fieldName(kind)} · {item.id}</span>
              ) : (
                <AgentChip target={{ kind, id: item.id }} label={item.label ?? fieldName(kind)} />
              )}
              {item.note && <p className="whitespace-pre-wrap">{item.note}</p>}
            </li>
          ))}
        </ul>
      </div>
      <div>
        <h3 className="font-semibold">Purser’s record</h3>
        {overlap && <p className="text-muted-foreground">{name} worked on other requests at the same time. Some changes here may belong to those requests.</p>}
        {!record.length && <p className="text-muted-foreground">No changes recorded.</p>}
        <ul className="mt-2 divide-y divide-border">
          {record.map((item) => {
            const report = reportedByEntity.get(recordKey(item));
            const label = report?.label ?? item.label;
            const undo = item.undo && undoLabels[item.undo.tool];
            return (
              <li key={item.audit_id} className="space-y-1.5 py-2">
                <p className="flex flex-wrap items-center gap-1.5">
                  <span className="font-medium">{label ?? fieldName(item.entity_type)} · {item.action.split(".").at(-1)?.replaceAll("_", " ")}</span>
                  {!report && item.entity_id && <span className="rounded bg-muted px-1.5 text-xs text-muted-foreground">not reported</span>}
                </p>
                {!label && item.entity_id && <p className="text-xs text-muted-foreground">{item.entity_id}</p>}
                <p className="text-xs text-muted-foreground">{timestamp(item.at)}</p>
                <Fields before={item.before} after={item.after} />
                {item.entity_type === "transaction" && item.entity_id && (
                  <AgentChip history target={{ kind: "transaction", id: item.entity_id }} label="Transaction history" />
                )}
                {undo && <p className="text-xs text-muted-foreground">{undo}</p>}
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
