import { cn } from "../lib/utils";

/* Every screen links to the instance's source code. Both
 * targets are server routes, not SPA routes: /source redirects to
 * PURSER_SOURCE_URL, and /third-party-licenses.txt is written beside the
 * bundle by the Vite build. */
export default function SourceFooter({ className }: { className?: string }) {
  return (
    <footer className={cn("px-6 py-4 text-center text-xs text-muted-foreground", className)}>
      Purser is licensed under the{" "}
      <a
        className="underline"
        href="https://polyformproject.org/licenses/noncommercial/1.0.0"
        target="_blank"
        rel="noreferrer"
      >
        PolyForm Noncommercial 1.0.0
      </a>
      .{" "}
      <a className="underline" href="/source" target="_blank" rel="noreferrer">
        Source code
      </a>
      {" · "}
      <a className="underline" href="/third-party-licenses.txt" target="_blank" rel="noreferrer">
        Third-party licences
      </a>
    </footer>
  );
}
