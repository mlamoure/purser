import { useEffect, useRef, useState } from "react";

/** The container's width, followed as it resizes (720 where ResizeObserver
 * is missing, as in tests), so an SVG chart draws at 1:1 and text stays
 * crisp. Shared by the balance chart (#594) and the budget chart (#706). */
export function useWidth<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(720);
  useEffect(() => {
    const node = ref.current;
    if (!node || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.round(entry.contentRect.width);
      if (next > 0) setWidth(next);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}
