import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { hashKey, useQuery, useQueryClient, type QueryFilters } from "@tanstack/react-query";
import { useLocation } from "react-router-dom";
import { AgentBar } from "./AgentBar";
import { revealTarget, targetElement, type Target } from "./AgentChip";
import type { AgentPresence } from "./AgentGroup";
import { AgentPanel, type PanelSelection, type PanelView } from "./AgentPanel";
import { AskPopover } from "./AskPopover";
import { notifyUnauthorized } from "../lib/api";
import { liveBridge, useLiveConnected, type Changed } from "../lib/live";
import { captureChangedRows, refreshLedgerNotice, type HighlightRow } from "./liveHighlights";
import { ConnectSteps } from "./ConnectSteps";
import { ChangeRequestStatus } from "./ChangeRequestStatus";
import { pickItems, PickLayer, PickStrip } from "./PickLayer";
import {
  MAX_ANCHORS,
  type AgentCompose,
  type AgentMode,
  type AgentSettings,
  type Filters,
  type OpenPopover,
  type PageView,
  type PickedItem,
  type SendRequest,
  type StartingQuestions,
  startingQuestions,
} from "./types";

export type AgentSummary = {
  queued: number;
  claimed: number;
  answeredUnseen: number;
  agent: AgentPresence;
};

export type AgentUiClient = {
  getSummary: (signal?: AbortSignal) => Promise<AgentSummary>;
  getSettings: (signal?: AbortSignal) => Promise<AgentSettings & { publicUrl?: string }>;
  send: (request: SendRequest) => Promise<{ id: string }>;
  clear: () => Promise<void>;
  save: (changes: Partial<AgentSettings>) => Promise<void>;
  /** Starting questions per kind and mode, shipped with Purser. */
  getQuestions: (signal?: AbortSignal) => Promise<StartingQuestions>;
};

const SUMMARY_KEY = ["agent-requests", "summary"] as const;
const SETTINGS_KEY = ["agent-ui", "settings"] as const;
const QUESTIONS_KEY = ["agent-ui", "questions"] as const;
const REFETCH_MS = 30_000;
// A row notice whose write changed nothing a subscription shows still glows
// its named rows, once this long has passed without an update.
const NAMED_ONLY_MS = 1_000;
const NO_ITEMS: PickedItem[] = [];

function mergeChanged(messages: Changed[]): Changed {
  const entities = new Map<string, Changed["entities"][number]>();
  const requests = new Set<string>();
  for (const message of messages) {
    message.entities.forEach((entity) => entities.set(`${entity.type}\n${entity.id}`, entity));
    message.request_ids?.forEach((id) => requests.add(id));
  }
  return {
    type: "changed",
    entities: [...entities.values()],
    token_id: messages.find((message) => message.token_id)?.token_id,
    request_ids: requests.size ? [...requests] : undefined,
  };
}

type AgentUi = {
  summary: AgentSummary | undefined;
  settings: AgentSettings | undefined;
  settingsError: Error | null;
  canAsk: boolean;
  startPick: (mode: AgentMode) => void;
  openPopover: OpenPopover;
  openPanel: (threadId?: string, view?: PanelView) => void;
  closePanel: () => void;
  closePanelOnPhone: () => void;
  panel: PanelSelection | null;
  activeChangeId: string | null;
  subscribeChanged: (listener: (message: Changed) => void) => () => void;
  registerHighlightRow: (row: HighlightRow) => () => void;
  showConnect: (anchor: HTMLElement) => void;
  saveSettings: (changes: Partial<AgentSettings>) => Promise<void>;
  setPageFilters: (filters: Filters | null) => void;
};

const AgentContext = createContext<AgentUi | null>(null);
const PHONE_QUERY = "(max-width: 767px)";

export function useAgentUi() {
  return useContext(AgentContext);
}

/** Pages with filters outside the URL add the ones their data is using. */
export function useAgentPageFilters(filters: Filters) {
  const set = useAgentUi()?.setPageFilters;
  useLayoutEffect(() => { set?.(filters); });
  useLayoutEffect(() => () => set?.(null), [set]);
}

const POSTING_FILTERS = ["include_accounts", "exclude_accounts", "include_account_types", "exclude_account_types"];
const URL_FILTERS = new Map([
  ["/", ["networth"]],
  ["/transactions", ["q", "account", "category", "payee", "status", "start", "end", "needs_review", "sort", "direction", "offset", ...POSTING_FILTERS]],
  ["/spending", ["period", "start", "end", "chart", "view", ...POSTING_FILTERS]],
  ["/needs-attention", ["type", "card"]],
  ["/selection", ["id"]],
  ["/settings/audit", ["view", "since", "until", "extra", "privacy", "account_id", "data_type", "outcome"]],
]);

function filtersFromSearch(pathname: string, search: string): Filters {
  // Store controls the view actually uses. An arbitrary URL parameter can
  // contain credentials and should never become part of the request.
  const keys = /^\/accounts\/[^/]+$/.test(pathname)
    ? ["history", "forecast", "transaction"]
    : URL_FILTERS.get(pathname) ?? [];
  const params = new URLSearchParams(search);
  return Object.fromEntries(keys.flatMap((key) => {
    const values = params.getAll(key);
    return values.length ? [[key, values.length === 1 ? values[0] : values]] : [];
  }));
}

type Composer = AgentCompose & { view: PageView; error?: string };

export function AgentProvider({
  client,
  isAdmin,
  live = false,
  children,
}: {
  client: AgentUiClient;
  isAdmin: boolean;
  live?: boolean;
  children: ReactNode;
}) {
  const queryClient = useQueryClient();
  const { pathname, search, key, state } = useLocation();
  const location = useRef({ pathname, key });
  const localFilters = useRef<Filters | null>(null);
  const highlightRows = useRef(new Set<HighlightRow>());
  const highlightView = useRef({ controller: new AbortController(), pending: null as Promise<void> | null });
  const clearHighlights = useCallback(() => {
    highlightRows.current.forEach((row) => row.clear());
  }, []);
  const highlightViewChanged = useCallback(() => {
    highlightView.current.controller.abort();
    highlightView.current = { controller: new AbortController(), pending: null };
    clearHighlights();
  }, [clearHighlights]);
  const setPageFilters = useCallback((filters: Filters | null) => {
    if (hashKey([localFilters.current]) !== hashKey([filters])) highlightViewChanged();
    localFilters.current = filters;
  }, [highlightViewChanged]);
  const registerHighlightRow = useCallback<AgentUi["registerHighlightRow"]>((row) => {
    highlightRows.current.add(row);
    return () => { highlightRows.current.delete(row); };
  }, []);
  useLayoutEffect(() => {
    if (highlightView.current.controller.signal.aborted) highlightViewChanged();
    return () => { highlightView.current.controller.abort(); };
  }, [highlightViewChanged]);
  const page = useRef<HTMLDivElement>(null);
  const focusReturn = useRef<HTMLElement | null>(null);
  const [pickMode, setPickMode] = useState<AgentMode | null>(null);
  const [picked, setPicked] = useState(NO_ITEMS);
  const [composer, setComposer] = useState<Composer | null>(null);
  // "Add another item": the composer waits while the person picks (#1341 2c).
  const [adding, setAdding] = useState<Composer | null>(null);
  const [draft, setDraft] = useState("");
  const draftRevision = useRef(0);
  const [sending, setSending] = useState(false);
  const inFlight = useRef(false);
  const [connect, setConnect] = useState<HTMLElement | null>(null);
  const [panel, setPanel] = useState<PanelSelection | null>(null);
  const panelOpener = useRef<HTMLElement | null>(null);
  const [phone, setPhone] = useState(() => window.matchMedia?.(PHONE_QUERY).matches ?? false);
  const [trackedChanges, setTrackedChanges] = useState<{ id: string; afterSeq: number }[]>([]);
  const activeChangeId = trackedChanges.at(-1)?.id ?? null;
  const [changeResults, setChangeResults] = useState<HTMLDivElement | null>(null);
  const changeListeners = useRef(new Set<(message: Changed) => void>());
  const subscribeChanged = useCallback<AgentUi["subscribeChanged"]>((listener) => {
    changeListeners.current.add(listener);
    return () => { changeListeners.current.delete(listener); };
  }, []);
  const refreshAfterNotice = useCallback(async (filters: QueryFilters) => {
    // Invalidation alone shares the in-flight promise on a first read.
    // Start a new read after the commit, even before the query has data.
    await queryClient.cancelQueries(filters);
    await queryClient.invalidateQueries(filters);
  }, [queryClient]);
  // Row notices wait for the updates of the same write: the glow compares
  // what the rows showed before those updates with what they show after.
  const recentChanges = useRef<{ messages: Changed[]; timer?: number }>({ messages: [] });
  const takeChanges = useCallback(() => {
    const recent = recentChanges.current;
    window.clearTimeout(recent.timer);
    const messages = recent.messages;
    recentChanges.current = { messages: [] };
    return messages.filter((message) => !message.bulk);
  }, []);
  const onChanged = useCallback((message: Changed) => {
    changeListeners.current.forEach((listener) => listener(message));
    const recent = recentChanges.current;
    recent.messages.push(message);
    window.clearTimeout(recent.timer);
    recent.timer = window.setTimeout(() => {
      const named = takeChanges();
      if (named.length) captureChangedRows(highlightRows.current, mergeChanged(named))()(false, false);
    }, NAMED_ONLY_MS);
  }, [takeChanges]);
  const onUpdates = useCallback((hashes: Set<string>) => {
    const named = takeChanges();
    const filters: QueryFilters = { predicate: (query) => hashes.has(query.queryHash) };
    if (!named.length) {
      // A refresh with no row notice (an ID-free change, the agent queue,
      // time passing) updates the page without a glow.
      void refreshAfterNotice(filters);
      return;
    }
    const view = highlightView.current;
    const prepare = captureChangedRows(highlightRows.current, mergeChanged(named));
    const refresh = async () => {
      if (view.controller.signal.aborted) return;
      await refreshLedgerNotice(queryClient, filters, view.controller.signal, prepare);
    };
    // Keep one independent refresh per burst. Concurrent bursts must not
    // cancel one another's reads or share their attribution.
    const next = view.pending ? view.pending.then(refresh, refresh) : refresh();
    view.pending = next;
    const release = () => {
      if (view.pending === next) view.pending = null;
    };
    void next.then(release, release);
  }, [queryClient, refreshAfterNotice, takeChanges]);
  const onLiveOpen = useCallback(() => {
    // Reads made over HTTP while the socket was closed become subscriptions.
    void refreshAfterNotice({ type: "active" });
  }, [refreshAfterNotice]);
  const handlers = useRef({ onChanged, onUpdates, onOpen: onLiveOpen });
  handlers.current = { onChanged, onUpdates, onOpen: onLiveOpen };
  useEffect(() => {
    if (!live) return;
    liveBridge.start(queryClient, {
      onChanged: (message) => handlers.current.onChanged(message),
      onUpdates: (hashes) => handlers.current.onUpdates(hashes),
      onOpen: () => handlers.current.onOpen(),
    }, notifyUnauthorized);
    return () => liveBridge.stop();
  }, [live, queryClient]);
  const connected = useLiveConnected() && live;
  useEffect(() => () => window.clearTimeout(recentChanges.current.timer), []);
  useEffect(() => {
    if (!live || connected) return;
    const timer = window.setInterval(() => {
      void refreshAfterNotice({
        queryKey: ["agent-requests"],
        type: "active",
        predicate: (query) => query.queryKey[1] !== "summary",
      });
    }, REFETCH_MS);
    return () => window.clearInterval(timer);
  }, [connected, live, refreshAfterNotice]);
  const summary = useQuery({
    queryKey: SUMMARY_KEY,
    queryFn: ({ signal }) => client.getSummary(signal),
    refetchInterval: connected ? false : REFETCH_MS,
  });
  const settings = useQuery({
    queryKey: SETTINGS_KEY,
    queryFn: ({ signal }) => client.getSettings(signal),
    refetchInterval: connected ? false : REFETCH_MS,
  });

  const questions = useQuery({
    queryKey: QUESTIONS_KEY,
    queryFn: ({ signal }) => client.getQuestions(signal),
    // They change only with Purser itself.
    staleTime: Infinity,
    enabled: composer != null,
  });

  const visible = !!summary.data && settings.data?.enabled === true;
  const canAsk = visible && summary.data?.agent.state !== "never";
  const activePick = canAsk ? pickMode : null;
  const activeCompose = canAsk ? composer : null;
  const pickedItems = activeCompose?.items ?? (activePick ? picked : NO_ITEMS);
  const panelVisible = visible && !!panel;

  useEffect(() => {
    const media = window.matchMedia?.(PHONE_QUERY);
    if (!media) return;
    const update = () => setPhone(media.matches);
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);

  useEffect(() => {
    const target = (state as { agentTarget?: Target } | null)?.agentTarget;
    if (!target || !page.current) return;
    const observer = new MutationObserver(reveal);
    const timeout = window.setTimeout(() => observer.disconnect(), 10_000);
    function reveal() {
      const element = targetElement(target!);
      if (!element) return;
      observer.disconnect();
      window.clearTimeout(timeout);
      revealTarget(element);
    }
    observer.observe(page.current, { childList: true, subtree: true });
    reveal();
    return () => {
      observer.disconnect();
      window.clearTimeout(timeout);
    };
  }, [key, state]);

  useLayoutEffect(() => {
    if (location.current.key !== key || location.current.pathname !== pathname) {
      highlightViewChanged();
      setPickMode(null);
      setPicked(NO_ITEMS);
      setComposer(null);
      setAdding(null);
      setConnect(null);
      if (location.current.pathname !== pathname) setDraft("");
      location.current = { key, pathname };
    }
  }, [highlightViewChanged, key, pathname]);

  useLayoutEffect(() => {
    if (!canAsk) {
      setPickMode(null);
      setPicked(NO_ITEMS);
      setComposer(null);
      setAdding(null);
    }
  }, [canAsk]);

  const startPick = useCallback((mode: AgentMode) => {
    if (!canAsk) return;
    focusReturn.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setComposer(null);
    setAdding(null);
    setPicked(NO_ITEMS);
    setPickMode((previous) => previous === mode ? null : mode);
  }, [canAsk]);
  const cancelPick = useCallback(() => {
    setPickMode(null);
    setPicked(NO_ITEMS);
    // Cancelling "add another item" goes back to the request as it was.
    if (adding) setComposer(adding);
    else focusReturn.current?.focus();
    setAdding(null);
  }, [adding]);
  const currentView = useCallback((): PageView => ({
    route: pathname,
    title: document.title.replace(/ · Purser$/, "") || page.current?.querySelector("h1")?.textContent || "Purser",
    filters: { ...filtersFromSearch(pathname, search), ...localFilters.current },
  }), [pathname, search]);
  const begin = useCallback((items: PickedItem[], mode: AgentMode, text?: string) => {
    setPickMode(null);
    setPicked(NO_ITEMS);
    setAdding(null);
    // Opening another composer starts a new edit, even with the retained text.
    draftRevision.current += 1;
    if (text !== undefined) setDraft(text);
    setComposer({ mode, items: items.slice(0, MAX_ANCHORS), view: currentView() });
  }, [currentView]);
  const openPopover = useCallback<OpenPopover>((items, mode = "question", text, returnTo) => {
    if (!canAsk || items.length === 0) return;
    focusReturn.current = returnTo ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    begin(items, mode, text);
  }, [begin, canAsk]);
  const select = (item: PickedItem, extend: boolean) => {
    if (!activePick) return;
    const selection = pickItems(picked, item);
    if (extend) setPicked(selection);
    else begin(selection, activePick);
  };
  /** Back to pick mode with the request's items picked, its mode and its
   * words kept: the next pick joins them (#1341 2c). */
  const addItem = () => {
    if (!activeCompose) return;
    setAdding(activeCompose);
    setComposer(null);
    setPicked(activeCompose.items);
    setPickMode(activeCompose.mode);
  };
  const askPage = (anchor: HTMLElement) => {
    const view = currentView();
    openPopover([{ anchor: { kind: "page", ...view }, label: view.title, element: anchor }], "question", undefined, anchor);
  };
  const openPanel = useCallback((threadId?: string, view?: PanelView) => {
    setPanel((current) => {
      if (!current) panelOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      return { threadId, view };
    });
  }, []);
  const closePanel = useCallback(() => {
    setPanel(null);
    window.requestAnimationFrame(() => panelOpener.current?.focus());
  }, []);
  const closePanelOnPhone = useCallback(() => { if (phone) closePanel(); }, [closePanel, phone]);
  const trackChange = useCallback((id: string, afterSeq = 0) => {
    setTrackedChanges((current) => current.some((change) => change.id === id) ? current : [...current, { id, afterSeq }]);
  }, []);
  const dismissChange = useCallback((id: string) => {
    setTrackedChanges((current) => current.filter((change) => change.id !== id));
  }, []);
  const showConnect = useCallback((anchor: HTMLElement | null) => {
    if (anchor) setConnect(anchor);
  }, []);

  const refreshSummary = useCallback(() => queryClient.invalidateQueries({ queryKey: SUMMARY_KEY }), [queryClient]);
  const saveSettings = useCallback(async (changes: Partial<AgentSettings>) => {
    await client.save(changes);
    await Promise.all([queryClient.invalidateQueries({ queryKey: SETTINGS_KEY }), refreshSummary()]);
  }, [client, queryClient, refreshSummary]);
  const clear = async () => {
    await client.clear();
    await queryClient.invalidateQueries({ queryKey: ["agent-requests"] });
  };
  const send = async () => {
    if (!activeCompose || inFlight.current) return;
    inFlight.current = true;
    setSending(true);
    const sentFrom = location.current;
    const sentRevision = draftRevision.current;
    setComposer({ ...activeCompose, error: undefined });
    try {
      const request: SendRequest = {
        mode: activeCompose.mode,
        text: draft,
        anchors: await Promise.all(activeCompose.items.map((item) => item.resolve ? item.resolve() : item.anchor)),
        view: { route: activeCompose.view.route, filters: activeCompose.view.filters },
      };
      const result = await client.send(request);
      const sameLocation = location.current === sentFrom;
      if (request.mode === "change") trackChange(result.id);
      if (draftRevision.current === sentRevision && location.current.pathname === sentFrom.pathname) {
        setDraft("");
        setComposer((current) => current?.view === activeCompose.view ? null : current);
        if (sameLocation && request.mode === "question") openPanel(result.id);
      }
      await queryClient.invalidateQueries({ queryKey: ["agent-requests"] });
    } catch (failure) {
      if (draftRevision.current === sentRevision && location.current === sentFrom) {
        const error = failure instanceof Error ? failure.message : "Could not send your agent request.";
        setComposer((current) => current?.view === activeCompose.view ? { ...current, error } : current);
      }
    } finally {
      inFlight.current = false;
      setSending(false);
    }
  };

  const context = useMemo<AgentUi>(() => ({
    summary: summary.data,
    settings: settings.data,
    settingsError: settings.error ?? summary.error,
    canAsk,
    startPick,
    openPopover,
    openPanel,
    closePanel,
    closePanelOnPhone,
    panel,
    activeChangeId,
    subscribeChanged,
    registerHighlightRow,
    showConnect,
    saveSettings,
    setPageFilters,
  }), [
    activeChangeId, canAsk, closePanel, closePanelOnPhone, openPanel, openPopover, panel, saveSettings,
    registerHighlightRow, setPageFilters, settings.data, settings.error, showConnect, startPick, subscribeChanged, summary.data, summary.error,
  ]);

  const publicUrl = settings.data?.publicUrl ?? window.location.origin;
  return (
    <AgentContext.Provider value={context}>
      <div inert={phone && panelVisible || undefined} className={panelVisible ? "xl:mr-[clamp(0px,calc(114rem_-_100vw),25rem)]" : undefined}>
        {visible && summary.data && settings.data && (
          <AgentBar
            summary={summary.data}
            expireDays={settings.data.expireDays}
            publicUrl={publicUrl}
            isAdmin={isAdmin}
            pickMode={activePick}
            onPick={startPick}
            onPage={askPage}
            onPanel={openPanel}
            onConnect={showConnect}
            onClear={clear}
          />
        )}
        {activePick && summary.data && (
          <PickStrip mode={activePick} name={summary.data.agent.name} cancel={cancelPick} adding={!!adding} />
        )}
        {visible && summary.data && trackedChanges.map(({ id, afterSeq }) => (
          <ChangeRequestStatus key={id} id={id} afterSeq={afterSeq} name={summary.data!.agent.name} resultTarget={changeResults} untrack={dismissChange} />
        ))}
        {!!trackedChanges.length && (
          <div ref={setChangeResults} className="pointer-events-none fixed inset-x-3 bottom-3 z-35 grid max-h-[50dvh] gap-2 overflow-y-auto sm:inset-x-auto sm:right-6 sm:bottom-6 sm:w-96" />
        )}
        <div ref={page} data-agent-picking={activePick ? "" : undefined}>{children}</div>
      </div>
      {panelVisible && panel && summary.data && (
        <AgentPanel
          selection={panel}
          agent={summary.data.agent}
          close={closePanel}
          open={openPanel}
          trackChange={trackChange}
          phone={phone}
          composerOpen={!!activeCompose}
        />
      )}
      <PickLayer page={page} mode={activePick} items={pickedItems} cancel={cancelPick} select={select} />
      {activeCompose && summary.data && (
        <AskPopover
          compose={activeCompose}
          agent={summary.data.agent}
          questions={startingQuestions(questions.data, activeCompose)}
          draft={draft}
          setDraft={(text) => {
            draftRevision.current += 1;
            setDraft(text);
          }}
          onMode={(mode) => {
            if (mode === activeCompose.mode) return;
            draftRevision.current += 1;
            setComposer({ ...activeCompose, mode });
          }}
          onRemove={(item) => {
            draftRevision.current += 1;
            setComposer({ ...activeCompose, items: activeCompose.items.filter((pickedItem) => pickedItem !== item) });
          }}
          onAddItem={activeCompose.items.length < MAX_ANCHORS ? addItem : undefined}
          onClose={() => setComposer(null)}
          onSend={() => void send()}
          pending={sending}
          error={activeCompose.error}
          returnFocus={focusReturn.current}
        />
      )}
      {connect && settings.data && (
        <ConnectSteps
          anchor={connect}
          connected={summary.data?.agent.state === "connected"}
          enabled={settings.data.enabled}
          isAdmin={isAdmin}
          publicUrl={publicUrl}
          onClose={() => setConnect(null)}
          onDisable={() => saveSettings({ enabled: false })}
        />
      )}
    </AgentContext.Provider>
  );
}
