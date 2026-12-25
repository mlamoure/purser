import { useCallback, useEffect, useState } from "react";

/** The sidebar's width from `lg` up (#1557), in rem so it follows the
 * browser's font size like the rest of the page. */
export const SIDEBAR_DEFAULT_REM = 17;
export const SIDEBAR_MIN_REM = 14;
export const SIDEBAR_MAX_REM = 30;
/** What the page beside it always keeps: its width at the `lg` breakpoint
 * (64rem) with the default sidebar, the narrowest the desktop layouts are
 * made for (their tables are already tight there). */
const PAGE_MIN_REM = 64 - SIDEBAR_DEFAULT_REM;

/** Where this browser remembers the width the person chose, in rem. */
export const SIDEBAR_WIDTH_KEY = "purser.sidebar.width";

/** Pixels in one rem now. */
export function remPx(): number {
  return parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
}

/** The widest the sidebar may be in this window, in rem. */
function windowMax(): number {
  const room = window.innerWidth / remPx() - PAGE_MIN_REM;
  return Math.max(SIDEBAR_DEFAULT_REM, Math.min(SIDEBAR_MAX_REM, room));
}

const clamp = (rem: number, max: number) => Math.min(max, Math.max(SIDEBAR_MIN_REM, rem));

/** The stored width, the default when none is stored, it is not a number or
 * storage is blocked. */
function readWidth(): number {
  try {
    const stored = parseFloat(window.localStorage.getItem(SIDEBAR_WIDTH_KEY) ?? "");
    return Number.isFinite(stored) ? clamp(stored, SIDEBAR_MAX_REM) : SIDEBAR_DEFAULT_REM;
  } catch {
    return SIDEBAR_DEFAULT_REM;
  }
}

function writeWidth(rem: number): void {
  try {
    window.localStorage.setItem(SIDEBAR_WIDTH_KEY, String(rem));
  } catch {
    // Storage unavailable (private window, blocked site data).
  }
}

/** The width to draw, its limit in this window, and a setter that remembers
 * the choice. A narrow window limits only what is drawn: the chosen width
 * comes back when the window is wide again. */
export function useSidebarWidth() {
  const [chosen, setChosen] = useState(readWidth);
  const [max, setMax] = useState(windowMax);

  useEffect(() => {
    const onResize = () => setMax(windowMax());
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const setWidth = useCallback((rem: number) => {
    const next = clamp(rem, windowMax());
    setChosen(next);
    writeWidth(next);
  }, []);

  return { width: clamp(chosen, max), max, setWidth };
}
