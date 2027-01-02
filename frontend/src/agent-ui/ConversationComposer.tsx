import { type RefObject } from "react";
import { X } from "lucide-react";
import { Segmented } from "../components/Segmented";
import { Button, ErrorText } from "../components/ui";
import { AgentChip } from "./AgentChip";
import type { AgentPresence } from "./AgentGroup";
import { MAX_REQUEST_TEXT, pickKey, type AgentCompose, type AgentMode, type PickedItem } from "./types";

export type Draft = { mode: AgentMode; text: string };

type ComposerProps = {
  agent: AgentPresence;
  draft: Draft;
  onDraft: (draft: Draft) => void;
  onSend: () => void;
  pending: boolean;
  error?: string;
  input: RefObject<HTMLTextAreaElement | null>;
  starting?: boolean;
  hasItems?: boolean;
};

export function ConversationComposer({
  agent, draft, onDraft, onSend, pending, error, input, starting, hasItems = true,
}: ComposerProps) {
  const change = draft.mode === "change";
  const placeholder = change ? `What should ${agent.name} change?` : starting ? "Your question…" : "Ask a follow-up…";
  const canSend = hasItems && !!draft.text.trim() && draft.text.length <= MAX_REQUEST_TEXT && !pending;
  return (
    <form className="shrink-0 space-y-2 border-t border-border bg-card p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]" onSubmit={(event) => {
      event.preventDefault();
      if (canSend) onSend();
    }}>
      <Segmented label="Message mode" value={draft.mode} onChange={(mode) => onDraft({ ...draft, mode })}
        options={[
          { value: "question", label: "Ask", accessibleLabel: `Ask ${agent.name}` },
          { value: "change", label: "Change", accessibleLabel: `Have ${agent.name} change something` },
        ]}
        className="w-fit max-w-full [&>button[aria-pressed=true]]:bg-agent [&>button[aria-pressed=true]]:text-agent-foreground" />
      <textarea ref={input} aria-label={starting ? "Your message" : placeholder} placeholder={placeholder} disabled={pending && !starting}
        maxLength={MAX_REQUEST_TEXT} rows={2} value={draft.text}
        className="block w-full resize-y rounded-md border border-border bg-background p-2 text-sm focus-visible:ring-2 focus-visible:ring-agent"
        onChange={(event) => onDraft({ ...draft, text: event.target.value })}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.nativeEvent.isComposing) {
            event.preventDefault();
            if (canSend) onSend();
          }
        }} />
      {agent.state !== "connected" && <p className="text-xs font-medium text-warning">Not connected. This waits in the queue.</p>}
      {error && <ErrorText>{error}</ErrorText>}
      <div className="flex items-center justify-end gap-2">
        {draft.text.length >= MAX_REQUEST_TEXT - 200 && <span className="mr-auto text-xs text-muted-foreground">{draft.text.length}/{MAX_REQUEST_TEXT}</span>}
        <Button type="submit" size="sm" disabled={!canSend} className="bg-agent text-agent-foreground">
          {pending ? "Sending…" : change ? "Send" : "Ask"}
          <kbd className="hidden text-[10px] opacity-85 sm:inline" aria-hidden="true">
            {/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘↵" : "Ctrl↵"}
          </kbd>
        </Button>
      </div>
    </form>
  );
}

export type NewConversationProps = {
  compose: AgentCompose;
  questions: string[];
  draft: Draft;
  onDraft: (draft: Draft) => void;
  onRemove: (item: PickedItem) => void;
  onAdd?: () => void;
  onSend: () => void;
  pending: boolean;
  error?: string;
};

export function NewConversation({ agent, input, ...props }: NewConversationProps & {
  agent: AgentPresence;
  input: ComposerProps["input"];
}) {
  return (
    <>
      <section aria-label="About" className="grid max-h-[30%] shrink-0 grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-2 overflow-auto border-b border-border bg-muted/50 px-3 py-2 text-sm">
        <span className="pt-0.5 text-muted-foreground">About</span>
        <ul aria-label="Picked items" className="flex min-w-0 flex-wrap gap-1.5">
          {props.compose.items.map((item) => (
            <li key={pickKey(item)} className="inline-flex max-w-full items-center rounded-md bg-agent-soft">
              <AgentChip target={item.anchor} label={item.label} className="min-w-0 truncate" />
              <button type="button" aria-label={`Remove ${item.label}`} disabled={props.pending}
                className="shrink-0 rounded p-1 text-agent hover:bg-agent-border/40 focus-visible:ring-2 focus-visible:ring-agent"
                onClick={() => props.onRemove(item)}>
                <X size={13} aria-hidden="true" />
              </button>
            </li>
          ))}
        </ul>
        {props.onAdd && <button type="button" className="ml-auto rounded px-1 text-agent hover:underline focus-visible:ring-2 focus-visible:ring-agent"
          disabled={props.pending} onClick={props.onAdd}>+ Add</button>}
      </section>
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
        {!!props.questions.length && <ul aria-label="Starting questions" className="flex flex-wrap gap-1.5">
          {props.questions.map((question) => (
            <li key={question}>
              <button type="button" disabled={props.pending}
                className="rounded-md border border-agent-border px-2 py-1 text-left text-sm text-agent hover:bg-agent-soft focus-visible:ring-2 focus-visible:ring-agent"
                onClick={() => { props.onDraft({ ...props.draft, text: question }); input.current?.focus(); }}>
                {question}
              </button>
            </li>
          ))}
        </ul>}
        <p className="text-xs leading-5 text-muted-foreground">
          {props.draft.mode === "change"
            ? `${agent.name} may change what its access allows. Each row lights up on this page as it changes.`
            : `${agent.name} is asked to answer only and change nothing.`}
        </p>
      </div>
      <ConversationComposer agent={agent} input={input} starting hasItems={props.compose.items.length > 0}
        draft={props.draft} onDraft={props.onDraft} onSend={props.onSend} pending={props.pending} error={props.error} />
    </>
  );
}
