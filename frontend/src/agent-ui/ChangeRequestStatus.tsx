import { useEffect, useState } from "react";
import { useQueries } from "@tanstack/react-query";
import { X } from "lucide-react";
import { Spinner } from "./AgentPanel";
import { changesQuery, latestEntry, threadQuery } from "./panelClient";

export type TrackedChange = { id: string; afterSeq: number };

export function ChangeRequestStatus({ tracked, name, openId, open, untrack }: {
  tracked: TrackedChange[];
  name: string;
  openId: string | undefined;
  open: (id: string) => void;
  untrack: (id: string) => void;
}) {
  const [dismissed, setDismissed] = useState<Set<string>>(() => new Set());
  const threads = useQueries({ queries: tracked.map(({ id }) => threadQuery(id)) });
  const records = useQueries({ queries: tracked.map(({ id }, index) => {
    const thread = threads[index].data;
    return changesQuery(id, !!thread && thread.status !== "expired" && thread.status !== "cleared");
  }) });
  const openThread = threads.find(({ data }) => data?.id === openId)?.data;
  const openAnswers = openThread?.entries;
  useEffect(() => {
    if (openThread?.status === "answered") untrack(openThread.id);
    else if (openAnswers?.some((entry) => entry.kind === "answer" && !dismissed.has(entry.id))) {
      setDismissed((current) => new Set([...current, ...openAnswers.filter((entry) => entry.kind === "answer").map((entry) => entry.id)]));
    }
  }, [openThread, openAnswers, dismissed, untrack]);
  const terminal = threads.flatMap(({ data }) => data?.status === "expired" || data?.status === "cleared" ? [data.id] : []);
  useEffect(() => {
    terminal.forEach(untrack);
  }, [terminal, untrack]);

  const statuses = tracked.flatMap<{ id: string; at: string; answerId: string | null; text: string; finished: boolean }>(({ id, afterSeq }, index) => {
    const thread = threads[index].data;
    if (!thread || id === openId || thread.status === "cleared" || thread.status === "expired") return [];
    const changes = records[index].data;
    const person = (messageId: string | null | undefined) => thread.entries.find((entry) => entry.id === messageId);
    const active = person(thread.working_on);
    if (thread.status === "claimed" && active?.mode === "change" && active.seq >= afterSeq) {
      const line = active.text?.split(/\r?\n/, 1)[0];
      const count = changes?.active_changed;
      return [{
        id, at: thread.claimed_at ?? active.at, answerId: null, finished: false,
        text: `${name} is working${line ? ` on “${line}”` : ""}${count !== undefined ? ` · ${count} changed so far` : ""}`,
      }];
    }
    const answer = latestEntry(thread, (entry) => entry.kind === "answer" && entry.mode === "change" && entry.seq > afterSeq);
    if (!answer || dismissed.has(answer.id)) return [];
    const count = changes?.answer_changed[answer.id];
    if (answer.outcome !== "could_not" && count === undefined) return [];
    const line = person(answer.in_reply_to)?.text?.split(/\r?\n/, 1)[0];
    const request = line ? ` “${line}”` : "";
    return [{
      id, at: answer.at, answerId: answer.id, finished: thread.status === "answered",
      text: answer.outcome === "could_not" ? `${name} could not finish${request}`
        : `${name} finished${request} · changed ${count || "nothing"}`,
    }];
  });
  const status = statuses.sort((a, b) => Number(a.answerId !== null) - Number(b.answerId !== null)
    || Date.parse(b.at) - Date.parse(a.at))[0];
  if (!status) return null;
  const { id, answerId } = status;
  return (
    <div className="mb-3 flex items-center gap-2 rounded-md border border-agent-border bg-agent-soft px-3 py-2 text-sm text-agent">
      {!answerId && <Spinner />}
      <span className="min-w-0 flex-1 truncate" role="status">{status.text}</span>
      <button type="button" className="rounded font-semibold underline focus-visible:ring-2 focus-visible:ring-agent" onClick={() => open(id)}>Show</button>
      {answerId && <button type="button" aria-label="Dismiss" className="rounded p-0.5 text-muted-foreground hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
        onClick={() => {
          if (status.finished) untrack(id);
          else setDismissed((current) => new Set([...current, answerId]));
        }}>
        <X size={15} aria-hidden="true" />
      </button>}
    </div>
  );
}
