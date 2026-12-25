import { useRef } from "react";
import type { KeyboardEvent, PointerEvent } from "react";
import { remPx, SIDEBAR_DEFAULT_REM, SIDEBAR_MIN_REM } from "../lib/sidebarWidth";

/** One arrow key press. */
const STEP_REM = 1;

/** The handle on the sidebar's right edge (#1557), from `lg` up: drag it, or
 * focus it and use Left, Right, Home and End; a double-click or Enter restores
 * the default. The WAI-ARIA window splitter, its values in pixels. It lies
 * just outside the sidebar, so it never covers the accounts' scrollbar. */
export function SidebarResizer({
  controls,
  width,
  max,
  onResize,
}: {
  /** The sidebar's element id. */
  controls: string;
  /** In rem, as `onResize` takes it. */
  width: number;
  max: number;
  onResize: (rem: number) => void;
}) {
  const drag = useRef<{ x: number; width: number } | null>(null);

  const onPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    // Captured, the pointer keeps driving the handle (and its cursor) when it
    // runs ahead of it or leaves the window.
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { x: event.clientX, width };
  };
  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    const from = drag.current;
    // A click that does not move is not a choice of width.
    if (!from || event.clientX === from.x) return;
    onResize(from.width + (event.clientX - from.x) / remPx());
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const next = {
      ArrowLeft: width - STEP_REM,
      ArrowRight: width + STEP_REM,
      Home: SIDEBAR_MIN_REM,
      End: max,
      Enter: SIDEBAR_DEFAULT_REM,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    onResize(next);
  };

  const px = (rem: number) => Math.round(rem * remPx());
  return (
    <div
      role="separator"
      tabIndex={0}
      aria-label="Sidebar width"
      aria-orientation="vertical"
      aria-controls={controls}
      aria-valuemin={px(SIDEBAR_MIN_REM)}
      aria-valuemax={px(max)}
      aria-valuenow={px(width)}
      style={{ left: `${width}rem` }}
      // No text selection while dragging.
      onMouseDown={(event) => event.preventDefault()}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onLostPointerCapture={() => {
        drag.current = null;
      }}
      onDoubleClick={() => onResize(SIDEBAR_DEFAULT_REM)}
      onKeyDown={onKeyDown}
      className="group fixed inset-y-0 z-20 -ml-px hidden w-2 cursor-col-resize touch-none focus-visible:outline-none lg:block"
    >
      <div
        aria-hidden="true"
        className="h-full w-0.5 group-hover:bg-primary/40 group-focus-visible:bg-ring group-active:bg-primary"
      />
    </div>
  );
}
