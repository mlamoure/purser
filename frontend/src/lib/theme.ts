import { useCallback, useState } from "react";

/** The person's appearance choice (#818): follow the OS, or force a scheme. */
export type Appearance = "system" | "light" | "dark";

export const APPEARANCES: { value: Appearance; label: string }[] = [
  { value: "system", label: "System" },
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
];

/** Where the choice is kept. index.html reads the same key before first
 * paint and sets `data-theme`, so keep the two in step. */
export const THEME_STORAGE_KEY = "purser-theme";

function isAppearance(value: unknown): value is Appearance {
  return value === "system" || value === "light" || value === "dark";
}

/** The stored choice, System when none is stored or storage is blocked. */
export function readAppearance(): Appearance {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
    return isAppearance(stored) ? stored : "system";
  } catch {
    return "system";
  }
}

/** Paint `appearance` now (index.css keys the dark tokens on `data-theme`)
 * and remember it for the next visit. A blocked store keeps the choice for
 * this page only. */
export function applyAppearance(appearance: Appearance): void {
  document.documentElement.dataset.theme = appearance;
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, appearance);
  } catch {
    // Storage unavailable (private window, blocked site data).
  }
}

/** The current choice and a setter that applies and stores it. */
export function useAppearance(): [Appearance, (next: Appearance) => void] {
  const [appearance, setState] = useState<Appearance>(readAppearance);
  const set = useCallback((next: Appearance) => {
    applyAppearance(next);
    setState(next);
  }, []);
  return [appearance, set];
}
