import { Fragment, useEffect, useId, useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, LoaderCircle, Pencil, WandSparkles, X } from "lucide-react";
import { Hint } from "../components/Tooltip";
import { Button, ErrorText } from "../components/ui";
import { relativeTime } from "../lib/relativeTime";
import { AgentChip, anchorItem } from "./AgentChip";
import { AgentIcon, type AgentPresence } from "./AgentGroup";
import { AgentText } from "./AgentText";
import { AnswerChanges, AnswerLinks } from "./ChangedBox";
import { ConversationComposer, NewConversation, type Draft, type NewConversationProps } from "./ConversationComposer";
import { useConversationDates } from "./conversationDates";
import {
  changesQuery, getThreads, hasNewAnswer, latestAnswer, latestEntry, markSeen, reply, resend,
  THREAD_PAGE_SIZE, threadKey, threadListKey, threadQuery, type Thread, type ThreadChanges, type ThreadEntry, type ThreadItem,
} from "./panelClient";

export type PanelSelection = { threadId?: string; starting?: true };
export type TrackChange = (id: string, afterSeq?: number) => void;

const actionStyle = "rounded text-left text-sm font-medium text-agent hover:underline focus-visible:ring-2 focus-visible:ring-agent";

export function Spinner() {
  return <LoaderCircle size={14} className="shrink-0 motion-safe:animate-spin" aria-hidden="true" />;
}

function ThreadList({ select }: { select: (id: string) => void }) {
  const dates = useConversationDates();
  const query = useInfiniteQuery({
    queryKey: threadListKey,
    initialPageParam: null as ThreadItem | null,
    queryFn: ({ pageParam, signal }) => getThreads(pageParam, signal),
    getNextPageParam: (last) => last.length === THREAD_PAGE_SIZE ? last.at(-1) : undefined,
  });
  if (query.isPending) return <p role="status">Loading conversations…</p>;
  if (!query.data) return <ErrorText>{query.error?.message ?? "Could not load conversations."}</ErrorText>;
  const items = [...new Map(query.data.pages.flat().map((item) => [item.id, item])).values()];
  return (
    <>
      <h3 className="mb-2 font-semibold">Conversations</h3>
      {items.length === 0 && <p className="text-muted-foreground">No conversations yet.</p>}
      <ul className="divide-y divide-border">
        {items.map((item) => (
          <li key={item.id}>
            <button type="button" className="grid w-full grid-cols-[minmax(0,1fr)_auto] gap-x-2 gap-y-0.5 rounded-md px-2 py-2.5 text-left hover:bg-agent-soft focus-visible:ring-2 focus-visible:ring-agent" onClick={() => select(item.id)}>
              <span className="flex min-w-0 gap-1 font-semibold">
                <span className="truncate">{item.subject ?? "Subject unavailable"}</span>
                {item.subject_more > 0 && <span className="shrink-0 text-xs font-normal self-center">and {item.subject_more} more</span>}
              </span>
              <time dateTime={item.last_at} className="text-right text-xs text-muted-foreground self-center">{dates.listTime(item.last_at)}</time>
              <span className="truncate text-sm text-muted-foreground">
                {item.last_from === "person" && item.last_own && "You: "}{item.last_text ?? "Message unavailable"}
              </span>
              <span className="flex items-center justify-end gap-1.5 text-xs text-muted-foreground">
                {item.status === "claimed" && <span className="flex items-center gap-1.5 font-semibold text-agent"><Spinner />Working</span>}
                {"seen_at" in item && hasNewAnswer(item) && <span className="flex items-center gap-1.5 font-semibold text-agent">
                  <span className="size-2 rounded-full bg-agent" />New answer
                </span>}
                {item.status === "queued" && "Queued"}
                {item.status === "expired" && "Expired"}
                {item.status === "cleared" && "Cleared"}
              </span>
            </button>
          </li>
        ))}
      </ul>
      {query.isFetchNextPageError && <ErrorText>{query.error.message}</ErrorText>}
      {query.hasNextPage && <Button variant="outline" size="sm" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>
        {query.isFetchingNextPage ? "Loading…" : "Show older"}
      </Button>}
    </>
  );
}

function About({ anchors }: { anchors: Thread["anchors"] }) {
  const [expanded, setExpanded] = useState(false);
  const othersId = useId();
  const [first, ...others] = anchors;
  if (!first) return null;
  return (
    <section aria-label="About" className="max-h-[30%] shrink-0 space-y-1 overflow-auto border-b border-border bg-muted/50 px-3 py-2 text-sm">
      <div className="flex min-w-0 items-center gap-2">
        <span className="text-muted-foreground">About</span>
        <AgentChip target={first} label={anchorItem(first).label} className="min-w-0 truncate" />
        {!!others.length && <button type="button" className={`shrink-0 ${actionStyle}`}
          onClick={() => setExpanded(!expanded)} aria-controls={othersId} aria-expanded={expanded}>and {others.length} more</button>}
      </div>
      {!!others.length && <ul id={othersId} hidden={!expanded} className="space-y-1 pl-12">
        {others.map((anchor, index) => (
          <li key={index}><AgentChip target={anchor} label={anchorItem(anchor).label} /></li>
        ))}
      </ul>}
    </section>
  );
}

function PersonMessage({ entry, time }: { entry: ThreadEntry; time: string }) {
  return (
    <article className="flex flex-col items-end gap-1 break-words" aria-label="Person message">
      <p className="max-w-[85%] whitespace-pre-wrap rounded-xl rounded-br-sm bg-muted px-3 py-2">{entry.text ?? "Message unavailable"}</p>
      <p className="text-right text-xs text-muted-foreground">
        {!entry.own && <>{entry.author_name ?? "Purser user"} · </>}
        <time dateTime={entry.at}>{time}</time>{entry.mode === "change" && " · asked for a change"}
      </p>
    </article>
  );
}

function duration(seconds: number) {
  const unit = seconds >= 3600 ? "hour" : seconds >= 60 ? "minute" : "second";
  const value = Math.floor(seconds / (unit === "hour" ? 3600 : unit === "minute" ? 60 : 1));
  return new Intl.NumberFormat("en-US", { style: "unit", unit, unitDisplay: "long" }).format(value);
}

function Worked({ seconds, notes, time }: { seconds: number | null; notes: ThreadEntry[]; time: (at: string) => string }) {
  const label = seconds === null ? "Working notes" : `Worked for ${duration(seconds)}`;
  if (!notes.length) return seconds === null ? null : <p className="border-l-2 border-border pl-2 text-xs text-muted-foreground">{label}</p>;
  return (
    <details className="group border-l-2 border-border pl-2 text-xs text-muted-foreground">
      <summary className="cursor-pointer list-none rounded focus-visible:ring-2 focus-visible:ring-agent [&::-webkit-details-marker]:hidden">
        {label} <span aria-hidden="true" className="inline-block group-open:rotate-90">›</span>
      </summary>
      <ul className="mt-1 space-y-1">
        {notes.map((entry) => <li key={entry.id}><time dateTime={entry.at}>{time(entry.at)}</time> · {entry.text ?? "Activity unavailable"}</li>)}
      </ul>
    </details>
  );
}

function Answer({ entry, changes, agent, suggest, time }: {
  entry: ThreadEntry;
  changes: ThreadChanges | undefined;
  agent: AgentPresence;
  suggest?: (text: string) => void;
  time: string;
}) {
  return (
    <article className="space-y-2 break-words" aria-label="Agent answer">
      {entry.outcome === "could_not" && <p className="font-medium">{agent.name} could not finish this.</p>}
      {entry.text === null ? <p>Answer unavailable</p> : <AgentText text={entry.text} />}
      {changes ? <AnswerChanges entry={entry} changes={changes} name={agent.name} /> : <AnswerLinks refs={entry.refs} />}
      {entry.suggested_change && suggest && (
        <button type="button"
          className="inline-flex max-w-full items-start gap-2 rounded-md border border-agent-border px-2.5 py-1.5 text-left text-sm font-medium text-agent hover:bg-agent-soft focus-visible:ring-2 focus-visible:ring-agent"
          onClick={() => suggest(entry.suggested_change!)}>
          <WandSparkles size={15} className="mt-0.5 shrink-0" aria-hidden="true" />
          <span>Have {agent.name} {entry.suggested_change}</span>
        </button>
      )}
      <time dateTime={entry.at} className="block text-xs text-muted-foreground">{time}</time>
    </article>
  );
}

function Timeline({ thread, changes, agent, suggest }: {
  thread: Thread; changes: ThreadChanges | undefined; agent: AgentPresence; suggest?: (text: string) => void;
}) {
  const dates = useConversationDates();
  const entries = [];
  let notes: ThreadEntry[] = [];
  let lastDay = "";
  for (const entry of thread.entries) {
    if (entry.kind === "activity" || entry.kind === "system") {
      notes.push(entry);
      continue;
    }
    const day = dates.dayKey(entry.at);
    const divider = day !== lastDay && <p className="text-center text-xs text-muted-foreground">{dates.dayLabel(entry.at)}</p>;
    lastDay = day;
    entries.push(
      <Fragment key={entry.id}>
        {divider}
        {entry.kind === "answer" ? <>
          <Worked seconds={entry.worked_seconds} notes={notes} time={dates.time} />
          <Answer entry={entry} changes={changes} agent={agent} suggest={suggest} time={dates.time(entry.at)} />
        </> : <PersonMessage entry={entry} time={dates.time(entry.at)} />}
      </Fragment>,
    );
    if (entry.kind === "answer") notes = [];
  }
  const latestNote = [...notes].reverse().find((entry) => entry.kind === "activity" && thread.claimed_at !== null && Date.parse(entry.at) >= Date.parse(thread.claimed_at));
  const statusAt = thread.status === "claimed" ? latestNote?.at ?? thread.claimed_at
    : thread.status === "queued" ? thread.queued_at : null;
  return (
    <>
      {entries}
      {statusAt && dates.dayKey(statusAt) !== lastDay && <p className="text-center text-xs text-muted-foreground">{dates.dayLabel(statusAt)}</p>}
      {thread.status === "claimed" && <p className="flex items-baseline gap-2 text-sm text-agent" role="status">
        <Spinner /><span>{latestNote?.text ?? "Picked up"}{!!changes?.active_changed && ` · ${changes.active_changed} changed so far`}</span>
      </p>}
      {thread.status === "queued" && <p className="text-sm text-muted-foreground" role="status">
        Queued{agent.state !== "connected" && " · Not connected. This waits in the queue."}
      </p>}
    </>
  );
}

function ThreadView({ thread, agent, trackChange, open, drafts }: {
  thread: Thread;
  agent: AgentPresence;
  trackChange: TrackChange;
  open: (id: string) => void;
  drafts: Map<string, Draft>;
}) {
  const id = thread.id;
  const queryClient = useQueryClient();
  const answer = latestAnswer(thread);
  const changes = useQuery(changesQuery(id, !!answer || thread.status === "claimed"));
  const seenIds = useRef(new Set<string>());
  const body = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const [stored, setStored] = useState(() => drafts.get(id));
  const lastPerson = latestEntry(thread, (entry) => entry.kind === "question" || entry.kind === "reply");
  const draft = stored ?? { mode: lastPerson?.mode ?? thread.mode, text: "" };
  const setDraft = (next: Draft) => {
    drafts.set(id, next);
    setStored(next);
  };
  const closed = thread.status === "expired" || thread.status === "cleared";

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["agent-requests"] });
  const seen = useMutation({
    mutationFn: (answerId: string) => markSeen(id, answerId),
    onSuccess: (updated) => {
      queryClient.setQueryData(threadKey(id), updated);
      return refresh();
    },
  });
  const answerToSee = hasNewAnswer(thread) ? answer?.id : undefined;
  const mark = seen.mutate;
  useEffect(() => {
    if (!answerToSee || seenIds.current.has(answerToSee)) return;
    seenIds.current.add(answerToSee);
    mark(answerToSee);
  }, [answerToSee, mark]);
  const resent = useMutation({
    mutationFn: () => resend(id),
    onSuccess: async (replacement) => {
      if (replacement.mode === "change") trackChange(replacement.id);
      open(replacement.id);
      await refresh();
    },
  });
  const submit = useMutation({
    mutationFn: (message: Draft) => reply(id, message),
    onSuccess: async (updated, message) => {
      queryClient.setQueryData(threadKey(id), updated);
      drafts.delete(id);
      setStored(undefined);
      if (message.mode === "change") trackChange(id, updated.entries.at(-1)?.seq);
      await refresh();
      if (body.current) body.current.scrollTop = body.current.scrollHeight;
    },
  });
  useEffect(() => {
    if (body.current) body.current.scrollTop = body.current.scrollHeight;
  }, [id]);

  return (
    <>
      <About anchors={thread.anchors} />
      <div ref={body} className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4 text-sm">
        <Timeline thread={thread} changes={changes.data} agent={agent} suggest={closed ? undefined : (text) => {
          setDraft({ mode: "change", text });
          input.current?.focus();
        }} />
        {changes.isError && <ErrorText>{changes.error.message}</ErrorText>}
        {seen.isError && <div className="space-y-1"><ErrorText>{seen.error.message}</ErrorText>
          {answerToSee && <button type="button" className={actionStyle} onClick={() => mark(answerToSee)}>Mark answer seen</button>}
        </div>}
        {closed && <div className="space-y-2 border-t border-border pt-3">
          <p className="text-muted-foreground">{thread.status === "expired" ? "This request expired." : "This request was cleared."}</p>
          <Button size="sm" disabled={resent.isPending} onClick={() => resent.mutate()}>{resent.isPending ? "Resending…" : "Resend"}</Button>
          {resent.isError && <ErrorText>{resent.error.message}</ErrorText>}
        </div>}
      </div>
      {!closed && <ConversationComposer agent={agent} input={input} draft={draft} onDraft={setDraft} onSend={() => submit.mutate(draft)}
        pending={submit.isPending} error={submit.error?.message} />}
    </>
  );
}

export function AgentPanel({
  selection, agent, close, open, trackChange, phone, starting, newConversation, unseen, drafts,
}: {
  selection: PanelSelection;
  agent: AgentPresence;
  close: () => void;
  open: (id?: string) => void;
  trackChange: TrackChange;
  phone: boolean;
  starting: NewConversationProps | null;
  newConversation?: () => void;
  unseen: number;
  drafts: Map<string, Draft>;
}) {
  const title = useId();
  const dialog = useRef<HTMLElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const thread = useQuery(threadQuery(selection.threadId ?? "", !!selection.threadId));
  const otherUnseen = Math.max(0, unseen - (thread.data && hasNewAnswer(thread.data) ? 1 : 0));
  const haveBack = !!selection.threadId || !!starting;
  useEffect(() => {
    if (!selection.starting) {
      closeButton.current?.focus();
      return;
    }
    const field = input.current;
    field?.focus({ preventScroll: true });
    // A row menu can still be releasing its modal focus scope on this render.
    if (field && document.activeElement !== field) {
      const frame = window.requestAnimationFrame(() => field.focus({ preventScroll: true }));
      return () => window.cancelAnimationFrame(frame);
    }
  }, [selection]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      if (event.key === "Escape" && (phone || dialog.current?.contains(document.activeElement))) {
        event.preventDefault();
        close();
      } else if (phone && event.key === "Tab" && dialog.current) {
        const controls = [...dialog.current.querySelectorAll<HTMLElement>(
          "button:not(:disabled), textarea:not(:disabled), a[href], summary, [tabindex='0']",
        )].filter((element) => !element.closest("details:not([open])") || element.tagName === "SUMMARY");
        const active = document.activeElement;
        const edge = event.shiftKey ? controls[0] : controls.at(-1);
        if (!dialog.current.contains(active) || active === edge) {
          event.preventDefault();
          (event.shiftKey ? controls.at(-1) : controls[0])?.focus();
        }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [close, phone]);

  const lastHeard = relativeTime(agent.lastHeardAt);
  return (
    <aside ref={dialog} role="dialog" aria-modal={phone || undefined} aria-labelledby={title}
      className="fixed inset-0 z-40 flex min-h-0 flex-col border-l border-border bg-card shadow-xl md:left-auto md:w-[25rem]">
      <header className="flex shrink-0 items-center gap-2.5 border-b border-border p-3">
        {haveBack && <button type="button"
          aria-label={otherUnseen ? `Back to Conversations, ${otherUnseen} new ${otherUnseen === 1 ? "answer" : "answers"}` : "Back to Conversations"}
          onClick={() => open()} className="flex items-center gap-1 rounded p-1 hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring">
          <ArrowLeft size={17} aria-hidden="true" />
          {otherUnseen > 0 && <span aria-hidden="true" className="min-w-4 rounded-full bg-agent px-0.5 text-center text-xs text-agent-foreground">{otherUnseen}</span>}
        </button>}
        <AgentIcon iconUrl={agent.iconUrl} />
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-1.5 break-words">
          <h2 id={title} className="font-semibold">{agent.name}</h2>
          <Hint text={agent.tokenName ? `Token “${agent.tokenName}”` : null} focusable>
            <span>
              <span aria-hidden="true" className={`block size-2 rounded-full ${agent.state === "connected" ? "bg-success" : "bg-muted-foreground"}`} />
              {agent.state === "connected" && <span className="sr-only">Connected</span>}
            </span>
          </Hint>
          {thread.data?.status === "claimed" && <span className="text-xs text-muted-foreground">Working</span>}
          {agent.state !== "connected" && <span className="text-xs text-muted-foreground">Not connected{lastHeard && ` · last heard from ${lastHeard}`}</span>}
        </div>
        {newConversation && <Hint text="New Conversation" announced>
          <button type="button" aria-label="New Conversation" onClick={newConversation} className="rounded p-1.5 text-agent hover:bg-muted focus-visible:ring-2 focus-visible:ring-agent">
            <Pencil size={16} aria-hidden="true" />
          </button>
        </Hint>}
        <button ref={closeButton} type="button" aria-label="Close agent panel" onClick={close} className="rounded p-1.5 hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring">
          <X size={19} aria-hidden="true" />
        </button>
      </header>
      {starting ? <NewConversation agent={agent} input={input} {...starting} />
        : selection.threadId ? (
          thread.data ? <ThreadView key={thread.data.id} thread={thread.data} agent={agent} trackChange={trackChange} open={open} drafts={drafts} />
            : <div className="p-4">{thread.isError ? <ErrorText>{thread.error.message}</ErrorText> : <p role="status">Loading conversation…</p>}</div>
        ) : <div className="min-h-0 flex-1 overflow-y-auto p-4"><ThreadList select={open} /></div>}
    </aside>
  );
}
