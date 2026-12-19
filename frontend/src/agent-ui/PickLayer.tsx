import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import { Crosshair } from "lucide-react";
import { PICKABLE, pickedItem } from "./Pickable";
import { MAX_ANCHORS, pickKey, type AgentMode, type PickableElement, type PickedItem } from "./types";

function atTarget(target: EventTarget | null, page: HTMLElement): PickableElement | null {
  const element = target instanceof Element ? target.closest<PickableElement>(PICKABLE) : null;
  return element && page.contains(element) ? element : null;
}

export function pickItems(items: PickedItem[], next: PickedItem): PickedItem[] {
  const key = pickKey(next);
  const others = items.filter((item) => pickKey(item) !== key);
  if (others.length === MAX_ANCHORS) return items;
  return [...others, next];
}

export function PickStrip({ mode, name, cancel, adding = false }: {
  mode: AgentMode;
  name: string;
  cancel: () => void;
  /** Picking one more item for an open request. */
  adding?: boolean;
}) {
  return (
    <div className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-agent-border bg-agent-soft px-3 py-2 text-sm text-agent">
      <Crosshair size={16} aria-hidden="true" />
      <span className="min-w-40 flex-1" role="status">
        {adding
          ? "Click another item to add it to your request."
          : mode === "question"
          ? `Pick what to ask ${name} about: a row, a chart, a budget line, a bill, an account figure, a holding or a lot.`
          : `Pick what ${name} should change…`}
      </span>
      <button type="button" onClick={cancel} className="shrink-0 rounded text-xs focus-visible:ring-2 focus-visible:ring-agent">
        <kbd className="rounded border border-current px-1">Esc</kbd> to cancel
      </button>
    </div>
  );
}

/** One event boundary for all registered elements, including nested figures
 * and chart bars. Existing page controls keep their usual behavior outside
 * pick mode. */
export function PickLayer({
  page,
  mode,
  items,
  cancel,
  select,
}: {
  page: RefObject<HTMLDivElement | null>;
  mode: AgentMode | null;
  items: PickedItem[];
  cancel: () => void;
  select: (item: PickedItem, extend: boolean) => void;
}) {
  const [active, setActive] = useState<PickableElement | null>(null);
  const [position, setPosition] = useState<DOMRect | null>(null);
  const focusTargets = useRef(new Set<PickableElement>());

  useLayoutEffect(() => {
    if (!mode) return;
    const targets = focusTargets.current;
    return () => {
      for (const element of targets) element.removeAttribute("tabindex");
      targets.clear();
    };
  }, [mode]);

  useLayoutEffect(() => {
    const marked = items.flatMap(({ element }) => element ? [element] : []);
    for (const element of marked) element.setAttribute("data-agent-picked", "");
    return () => {
      for (const element of marked) element.removeAttribute("data-agent-picked");
    };
  }, [items]);

  useLayoutEffect(() => {
    if (!mode || !active) return;
    const update = () => setPosition(active.getBoundingClientRect());
    active.setAttribute("data-agent-active", "");
    update();
    window.addEventListener("scroll", update, true);
    window.addEventListener("resize", update);
    return () => {
      active.removeAttribute("data-agent-active");
      window.removeEventListener("scroll", update, true);
      window.removeEventListener("resize", update);
    };
  }, [active, mode]);

  useEffect(() => {
    const root = page.current;
    if (!root || !mode) {
      setActive(null);
      return;
    }
    const showTarget = (event: PointerEvent) => {
      if (event.pointerType !== "touch") setActive(atTarget(event.target, root));
    };
    const hideTarget = () => setActive(null);
    const showFocus = (event: FocusEvent) => setActive(atTarget(event.target, root));
    const pointerDown = (event: PointerEvent) => event.stopPropagation();
    const click = (event: MouseEvent) => {
      event.preventDefault();
      event.stopPropagation();
      const element = atTarget(event.target, root);
      const item = element && pickedItem(element);
      if (item) select(item, event.shiftKey);
    };
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        cancel();
      }
      if (event.key === "Tab") {
        const ordered = [...root.querySelectorAll<PickableElement>(PICKABLE)]
          .filter((element) => element.getClientRects().length || element === document.activeElement);
        if (!ordered.length) return;
        event.preventDefault();
        const current = ordered.findIndex((element) => element === document.activeElement);
        const next = current < 0
          ? (event.shiftKey ? ordered.length - 1 : 0)
          : (current + (event.shiftKey ? -1 : 1) + ordered.length) % ordered.length;
        const element = ordered[next];
        if (!element.hasAttribute("tabindex")) {
          element.setAttribute("tabindex", "-1");
          focusTargets.current.add(element);
        }
        element.focus();
      }
      if (event.key === "Enter") {
        const element = atTarget(event.target, root);
        if (!element) return;
        const item = pickedItem(element);
        if (!item) return;
        event.preventDefault();
        event.stopPropagation();
        select(item, event.shiftKey);
      }
    };
    root.addEventListener("pointerover", showTarget);
    root.addEventListener("pointerleave", hideTarget);
    root.addEventListener("pointerdown", pointerDown, true);
    root.addEventListener("click", click, true);
    document.addEventListener("focusin", showFocus);
    document.addEventListener("keydown", key, true);
    return () => {
      root.removeEventListener("pointerover", showTarget);
      root.removeEventListener("pointerleave", hideTarget);
      root.removeEventListener("pointerdown", pointerDown, true);
      root.removeEventListener("click", click, true);
      document.removeEventListener("focusin", showFocus);
      document.removeEventListener("keydown", key, true);
    };
  }, [cancel, mode, page, select]);

  const item = mode && active?.isConnected ? pickedItem(active) : undefined;
  return item && position ? createPortal(
    <div
      role="status"
      className="pointer-events-none fixed z-40 max-w-[calc(100vw-2rem)] truncate rounded bg-agent px-2 py-1 text-xs font-medium text-agent-foreground"
      style={{ left: Math.max(8, Math.min(position.left + 8, window.innerWidth - 180)), top: Math.max(4, position.top - 25) }}
    >
      {item.label}
    </div>,
    document.body,
  ) : null;
}
