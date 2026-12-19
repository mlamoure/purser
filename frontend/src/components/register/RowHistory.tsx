/* A register row's history (#981): a History button beside the row's More
 * actions, opening a popover with who made the row, how and when, and the
 * changes since, newest first. The owner: "we should have a way to see what
 * token / session created the transaction, and when. treat it more like a
 * audit log when you hover show details."
 *
 * - Hovering the button for 300 ms opens it as a preview; the pointer may
 *   move into it, and leaving both for 200 ms closes it.
 * - Click, tap, Enter or Space opens it pinned: it stays until Escape, a
 *   click outside, its × or the button again. Focus moves into it and comes
 *   back to the button when it closes. Tabbing past the button opens nothing.
 * - The history loads when it opens: one request per open, never one per
 *   row. What it shows is exactly what the API returned (lib/transactionHistory). */

import { useEffect, useId, useRef, useState, type PointerEvent, type ReactNode, type RefObject } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useInfiniteQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { CircleHelp, FileText, History, KeyRound, Landmark, UserRound, X } from "lucide-react";
import type { components } from "../../api/schema";
import { auditRequestLink } from "../../lib/auditLink";
import { useClock, useFormatTimestamp } from "../../lib/clock";
import { formatDate, formatTimestampDay } from "../../lib/dates";
import {
  changeBy,
  createdText,
  createdWords,
  fetchHistoryPage,
  type CreatedWords,
  type HistoryChange,
  type TransactionHistory,
} from "../../lib/transactionHistory";
import { cn } from "../../lib/utils";
import { Popover, PopoverClose, PopoverContent, PopoverTrigger } from "../Popover";
import { HOVER_OPEN_MS } from "../Tooltip";
import { Button } from "../ui";

type TransactionOut = components["schemas"]["TransactionOut"];

/** How long the pointer rests on the button before the preview opens: the
 * tooltips' delay (#1114). */
export { HOVER_OPEN_MS };
/** How long the pointer may be off both the button and the popover before
 * a preview closes. */
export const HOVER_CLOSE_MS = 200;

type Mode = "preview" | "pinned";

export function RowHistoryButton({ t }: { t: Pick<TransactionOut, "id" | "payee" | "description" | "date"> }) {
  const [params, setParams] = useSearchParams();
  const openFromLink = params.get("row_history") === "1" && params.get("transaction") === t.id;
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<Mode>("pinned");
  // The mode the popover had when it last closed: a preview hands no focus
  // back to the button (focus never left where it was).
  const modeRef = useRef<Mode>("pinned");
  modeRef.current = mode;
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  // A click outside closes it where the person clicked; anything else
  // (Escape, ×, the button) hands focus back to the button.
  const closedOutside = useRef(false);
  const titleId = useId();

  const clearTimer = () => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
  };
  useEffect(() => clearTimer, []);

  const openPinned = () => {
    clearTimer();
    closedOutside.current = false;
    setMode("pinned");
    setOpen(true);
  };
  useEffect(() => {
    if (!openFromLink) return;
    openPinned();
    setParams((current) => {
      current.delete("row_history");
      return current;
    }, { replace: true });
  }, [openFromLink, setParams]);
  // A preview the person then clicks becomes pinned: focus moves in now,
  // since Radix moves it only when the popover opens.
  const wasPinned = useRef(false);
  useEffect(() => {
    if (open && mode === "pinned" && wasPinned.current === false) closeButton.current?.focus();
    wasPinned.current = open && mode === "pinned";
  }, [open, mode]);

  const scheduleClose = () => {
    clearTimer();
    if (mode !== "preview") return;
    timer.current = setTimeout(() => setOpen(false), HOVER_CLOSE_MS);
  };
  const hoverStart = (e: PointerEvent) => {
    // A touch is a tap: it opens the popover pinned through click.
    if (e.pointerType !== "mouse") return;
    clearTimer();
    if (open) return;
    timer.current = setTimeout(() => {
      closedOutside.current = false;
      setMode("preview");
      setOpen(true);
    }, HOVER_OPEN_MS);
  };
  const hoverEnd = (e: PointerEvent) => {
    if (e.pointerType !== "mouse") return;
    if (open) scheduleClose();
    else clearTimer();
  };

  const subject = t.payee || t.description || "this transaction";
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        // Escape, a click outside, focus leaving, ×: Radix closes it.
        clearTimer();
        setOpen(next);
      }}
    >
      <PopoverTrigger asChild>
        <Button
          ref={trigger}
          size="sm"
          variant="ghost"
          aria-label={`History of ${subject}, ${formatDate(t.date)}`}
          className={cn(
            "h-8 w-8 border border-transparent px-0 text-muted-foreground",
            // Shown on the row's hover and on focus inside the row; always
            // on a touch screen, where it is a 44 px target.
            "opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100",
            "pointer-coarse:h-11 pointer-coarse:w-11 pointer-coarse:opacity-100",
            "data-[state=open]:border-border data-[state=open]:bg-muted data-[state=open]:text-foreground data-[state=open]:opacity-100",
          )}
          onPointerEnter={hoverStart}
          onPointerLeave={hoverEnd}
          onClick={(e) => {
            // Click, tap, Enter and Space: pinned, or closed when it already
            // was. Radix's own toggle would close a preview instead.
            e.preventDefault();
            if (open && mode === "pinned") {
              clearTimer();
              setOpen(false);
            } else openPinned();
          }}
        >
          <History aria-hidden="true" className="h-4 w-4" />
        </Button>
      </PopoverTrigger>
      {/* A fixed height cap (not Radix's available height, which always
          fits) lets it flip above a row near the bottom of the window. */}
      <PopoverContent
        aria-labelledby={titleId}
        className="flex max-h-[min(480px,calc(100vh-32px))] w-[352px] max-w-[calc(100vw-32px)] flex-col overflow-y-auto"
        onOpenAutoFocus={(e) => {
          if (modeRef.current === "preview") e.preventDefault();
        }}
        onInteractOutside={(e) => {
          // Radix takes a press on the button for one outside; it is not.
          if (!trigger.current?.contains(e.target as Node)) closedOutside.current = true;
        }}
        onCloseAutoFocus={(e) => {
          // Radix skips the button after any press outside, the button's own
          // included, so focus is handed back here. A preview never took it.
          e.preventDefault();
          if (modeRef.current === "pinned" && !closedOutside.current) trigger.current?.focus();
        }}
        onPointerEnter={(e) => {
          if (e.pointerType === "mouse") clearTimer();
        }}
        onPointerLeave={(e) => {
          if (e.pointerType === "mouse") scheduleClose();
        }}
      >
        <HistoryBody transactionId={t.id} titleId={titleId} closeButton={closeButton} />
      </PopoverContent>
    </Popover>
  );
}

const ICONS: Record<CreatedWords["icon"], ReactNode> = {
  person: <UserRound aria-hidden="true" className="h-4 w-4" />,
  token: <KeyRound aria-hidden="true" className="h-4 w-4" />,
  bank: <Landmark aria-hidden="true" className="h-4 w-4" />,
  file: <FileText aria-hidden="true" className="h-4 w-4" />,
  unknown: <CircleHelp aria-hidden="true" className="h-4 w-4" />,
  purser: (
    <span aria-hidden="true" className="text-sm font-bold text-primary">
      P
    </span>
  ),
};

const SECTION = "text-[11px] font-semibold uppercase tracking-[0.07em] text-muted-foreground";

function HistoryBody({
  transactionId,
  titleId,
  closeButton,
}: {
  transactionId: string;
  titleId: string;
  closeButton: RefObject<HTMLButtonElement | null>;
}) {
  // Mounted only while the popover is open, so this is the one request an
  // open makes; "Show older changes" fetches the next page. Closing keeps
  // only the newest page, so the next open refetches that one page rather
  // than every page loaded before.
  const queryClient = useQueryClient();
  useEffect(
    () => () => {
      queryClient.setQueryData<InfiniteData<TransactionHistory, string | null>>(
        ["transaction-history", transactionId],
        (data) => (data && data.pages.length > 1 ? { pages: data.pages.slice(0, 1), pageParams: data.pageParams.slice(0, 1) } : data),
      );
    },
    [queryClient, transactionId],
  );
  const history = useInfiniteQuery({
    queryKey: ["transaction-history", transactionId],
    queryFn: ({ pageParam }) => fetchHistoryPage(transactionId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last: TransactionHistory) => last.next_cursor ?? undefined,
  });
  const first = history.data?.pages[0];

  return (
    <div aria-busy={history.isPending}>
      <div className="flex items-center justify-between border-b border-border py-2 pl-4 pr-2">
        <h2 id={titleId} className="text-[13px] font-semibold">
          History
        </h2>
        <span className="flex items-center gap-2">
          {history.isPending && <span className="text-xs text-muted-foreground">Loading…</span>}
          <PopoverClose asChild>
            <Button
              ref={closeButton}
              size="sm"
              variant="ghost"
              className="h-7 w-7 px-0 text-muted-foreground pointer-coarse:h-11 pointer-coarse:w-11"
              aria-label="Close history"
            >
              <X aria-hidden="true" className="h-4 w-4" />
            </Button>
          </PopoverClose>
        </span>
      </div>
      {history.isPending ? (
        <HistorySkeleton />
      ) : history.isError || !first ? (
        <div className="flex flex-col items-start gap-2.5 px-4 py-3.5">
          <p role="alert">The history did not load.</p>
          <Button size="sm" variant="outline" onClick={() => history.refetch()} disabled={history.isFetching}>
            Try again
          </Button>
        </div>
      ) : (
        <HistoryLoaded
          first={first}
          changes={history.data.pages.flatMap((p) => p.changes)}
          hasMore={history.hasNextPage}
          loadingMore={history.isFetchingNextPage}
          moreFailed={history.isFetchNextPageError}
          onMore={() => history.fetchNextPage()}
        />
      )}
    </div>
  );
}

function HistorySkeleton() {
  return (
    <div className="flex flex-col gap-2.5 px-4 py-3.5" aria-hidden="true">
      <div className="flex items-center gap-3">
        <span className="h-8 w-8 shrink-0 rounded-full bg-muted" />
        <span className="flex flex-1 flex-col gap-2">
          <span className="h-2.5 w-3/5 rounded bg-muted" />
          <span className="h-2.5 w-4/5 rounded bg-muted" />
        </span>
      </div>
      <span className="ml-11 h-2.5 w-[70%] rounded bg-muted" />
    </div>
  );
}

function HistoryLoaded({
  first,
  changes,
  hasMore,
  loadingMore,
  moreFailed,
  onMore,
}: {
  first: TransactionHistory;
  changes: HistoryChange[];
  hasMore: boolean;
  loadingMore: boolean;
  moreFailed: boolean;
  onMore: () => void;
}) {
  const formatTimestamp = useFormatTimestamp();
  const timeZone = useClock().data?.timezone;
  const created = createdWords(first.created, (iso) => formatTimestampDay(iso, timeZone));
  const text = createdText(first.created);
  const when = created.at ? formatTimestamp(created.at) : null;

  return (
    <>
      <div className="flex flex-col gap-2.5 border-b border-border px-4 py-3.5">
        <h3 className={SECTION}>Created</h3>
        <div className="flex items-start gap-3">
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-muted text-muted-foreground">
            {ICONS[created.icon]}
          </span>
          <div className="flex min-w-0 flex-col gap-0.5">
            <span className="font-semibold">{created.who}</span>
            {created.how && <span className="text-[13px] text-muted-foreground">{created.how}</span>}
            {when && (
              <span className="text-[13px] text-muted-foreground">
                {created.whenPrefix ? `${created.whenPrefix} ${when}` : when}
              </span>
            )}
            {text && (
              <span className="break-words text-[13px]">
                <span className="text-muted-foreground">{text.label}: </span>
                {text.text}
              </span>
            )}
          </div>
        </div>
      </div>

      <div className="flex flex-col gap-2.5 px-4 pb-3 pt-3.5">
        <h3 className={SECTION}>Changes</h3>
        {changes.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">
            {first.may_be_incomplete
              ? `No changes in the last ${first.retention_days} days.`
              : "No changes since it was created."}
          </p>
        ) : (
          <ol className="flex flex-col">
            {changes.map((c, i) => {
              const last = i === changes.length - 1 && !hasMore;
              const by = changeBy(c);
              return (
                <li key={`${c.at}-${i}`} className="grid grid-cols-[12px_minmax(0,1fr)] gap-x-2.5">
                  <span aria-hidden="true" className="flex flex-col items-center pt-[7px]">
                    <span
                      className={cn("h-[7px] w-[7px] rounded-full", i === 0 ? "bg-foreground" : "bg-muted-foreground")}
                    />
                    {!last && <span className="mt-1 w-px flex-1 bg-border" />}
                  </span>
                  <div className={cn("flex min-w-0 flex-col gap-0.5", !last && "pb-3.5")}>
                    <span>
                      <span className="font-semibold">{c.label}</span>
                      {c.detail && ` ${c.detail}`}
                    </span>
                    <span className="text-[13px] text-muted-foreground">
                      <span className="font-medium text-foreground">{by.who}</span>
                      {by.how && ` · ${by.how}`}
                    </span>
                    <span className="flex justify-between gap-3 text-xs text-muted-foreground">
                      <span>{formatTimestamp(c.at)}</span>
                      {first.can_open_audit_log && c.request_id && (
                        <Link
                          to={auditRequestLink(c.request_id)}
                          className="font-medium text-primary hover:underline"
                        >
                          Audit log <span aria-hidden="true">↗</span>
                        </Link>
                      )}
                    </span>
                  </div>
                </li>
              );
            })}
          </ol>
        )}
        {hasMore && (
          <Button
            size="sm"
            variant="outline"
            className="ml-[22px] h-7 self-start px-2.5"
            disabled={loadingMore}
            onClick={onMore}
          >
            {loadingMore ? "Loading…" : "Show older changes"}
          </Button>
        )}
        {moreFailed && !loadingMore && (
          <p role="alert" className="text-xs text-destructive">
            The older changes did not load.
          </p>
        )}
      </div>

      {first.may_be_incomplete && (
        <p className="rounded-b-lg border-t border-border bg-muted px-4 py-2.5 text-xs text-muted-foreground">
          Changes are kept for {first.retention_days} days. Older ones are not shown.
        </p>
      )}
    </>
  );
}
