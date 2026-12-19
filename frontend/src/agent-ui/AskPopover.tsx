import { useId, useMemo, useRef, type FormEvent } from "react";
import { X } from "lucide-react";
import { Popover, PopoverAnchor, PopoverArrow, PopoverContent } from "../components/Popover";
import { Segmented, type SegmentedOption } from "../components/Segmented";
import { Button, ErrorText } from "../components/ui";
import { AgentIcon, type AgentPresence } from "./AgentGroup";
import { MAX_REQUEST_TEXT, pickKey, type AgentCompose, type AgentMode, type PickedItem } from "./types";

const modes: SegmentedOption<AgentMode>[] = [
  { value: "question", label: "Ask" },
  { value: "change", label: "Have it change something" },
];

export function AskPopover({
  compose,
  agent,
  questions = [],
  draft,
  setDraft,
  onMode,
  onRemove,
  onAddItem,
  onClose,
  onSend,
  pending,
  error,
  returnFocus,
}: {
  compose: AgentCompose;
  agent: AgentPresence;
  /** Starting questions for what was picked, to send or edit. */
  questions?: string[];
  draft: string;
  setDraft: (text: string) => void;
  onMode: (mode: AgentMode) => void;
  onRemove: (item: PickedItem) => void;
  /** Pick one more item for this request; absent at the limit. */
  onAddItem?: () => void;
  onClose: () => void;
  onSend: () => void;
  pending: boolean;
  error?: string;
  returnFocus?: HTMLElement | null;
}) {
  const heading = useId();
  const instruction = useId();
  const text = useRef<HTMLTextAreaElement>(null);
  const change = compose.mode === "change";
  const canSend = !!draft.trim() && draft.length <= MAX_REQUEST_TEXT && compose.items.length > 0 && !pending;
  const title = change ? `Have ${agent.name} change something` : `Ask ${agent.name}`;
  const element = compose.items.at(-1)?.element;
  const anchor = element?.isConnected ? element : returnFocus;
  const anchorRef = useMemo(() => ({
    current: { contextElement: anchor ?? undefined, getBoundingClientRect: () => {
      const rect = anchor?.getBoundingClientRect();
      if (!rect) return new DOMRect(window.innerWidth / 2, 48, 0, 0);
      // Keep the arrow in view when a register is wider than the phone.
      return new DOMRect(Math.max(8, rect.left), rect.top, Math.max(0, Math.min(rect.width, window.innerWidth - Math.max(8, rect.left) - 8)), rect.height);
    } },
  }), [anchor]);
  const closedFromOutside = useRef(false);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (canSend) onSend();
  };

  return (
    <Popover open onOpenChange={(open) => { if (!open) onClose(); }}>
      <PopoverAnchor virtualRef={anchorRef} />
      <PopoverContent
        aria-labelledby={heading}
        align="center"
        className="w-[29rem] max-w-[calc(100vw-16px)] space-y-3 border-agent-border p-3 shadow-xl sm:p-4"
        onOpenAutoFocus={(event) => { event.preventDefault(); text.current?.focus(); }}
        onInteractOutside={() => { closedFromOutside.current = true; }}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (!closedFromOutside.current) returnFocus?.focus();
        }}
      >
        <PopoverArrow className="fill-card stroke-agent-border" />
        <form onSubmit={submit} className="max-h-[calc(var(--radix-popover-content-available-height)-2rem)] space-y-3 overflow-y-auto">
          <h2 id={heading} className="flex items-center gap-2 font-semibold text-agent">
            <AgentIcon iconUrl={agent.iconUrl} small /> {title}
          </h2>
          <ul aria-label="Picked items" className="flex flex-wrap gap-1.5">
            {compose.items.map((item) => (
              <li
                key={pickKey(item)}
                className="inline-flex max-w-full items-center gap-1 rounded-md bg-agent-soft py-0.5 pl-1.5 pr-0.5 text-xs text-agent"
              >
                <span className="truncate">{item.label}</span>
                <button
                  type="button"
                  aria-label={`Remove ${item.label}`}
                  className="shrink-0 rounded p-1 hover:bg-agent-border/40 focus-visible:ring-2 focus-visible:ring-agent"
                  onClick={() => onRemove(item)}
                >
                  <X size={13} aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
          {onAddItem && (
            <button
              type="button"
              className="-mt-1.5 rounded-md text-xs font-medium text-agent hover:underline focus-visible:ring-2 focus-visible:ring-agent"
              onClick={onAddItem}
            >
              + add another item
            </button>
          )}
          <Segmented label="Request mode" options={modes} value={compose.mode} onChange={onMode} className="w-fit max-w-full rounded-md" />
          {questions.length > 0 && (
            <ul aria-label="Starting questions" className="flex flex-wrap gap-1.5">
              {questions.map((question) => (
                <li key={question}>
                  <button
                    type="button"
                    className="rounded-md border border-agent-border px-2 py-1 text-left text-xs text-agent hover:bg-agent-soft focus-visible:ring-2 focus-visible:ring-agent"
                    onClick={() => { setDraft(question); text.current?.focus(); }}
                  >
                    {question}
                  </button>
                </li>
              ))}
            </ul>
          )}
          <textarea
            ref={text}
            aria-label="Your message"
            aria-describedby={instruction}
            required
            maxLength={MAX_REQUEST_TEXT}
            value={draft}
            rows={3}
            className="block w-full rounded-md border border-border bg-background p-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-agent"
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) submit(event);
            }}
          />
          <p id={instruction} className="text-xs leading-5 text-muted-foreground">
            {change
              ? `${agent.name} may change what its access allows. Each row lights up on this page as it changes.`
              : `${agent.name} is asked to answer only and change nothing. The answer opens in its panel.`}
          </p>
          {agent.state !== "connected" && <p className="text-xs font-medium text-warning">Not connected. This waits in the queue.</p>}
          {error && <ErrorText>{error}</ErrorText>}
          <div className="flex flex-wrap items-center justify-end gap-2 border-t border-border pt-3">
            {change && <span className="mr-auto text-xs text-muted-foreground">Shift-click adds rows</span>}
            <Button type="button" size="sm" variant="outline" onClick={onClose}>Cancel</Button>
            <Button type="submit" size="sm" disabled={!canSend} className="bg-agent text-agent-foreground">
              {pending ? "Sending…" : change ? `Send to ${agent.name}` : "Ask"}
              <kbd className="hidden text-[10px] opacity-85 sm:inline" aria-hidden="true">
                {/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘↵" : "Ctrl↵"}
              </kbd>
            </Button>
          </div>
        </form>
      </PopoverContent>
    </Popover>
  );
}
