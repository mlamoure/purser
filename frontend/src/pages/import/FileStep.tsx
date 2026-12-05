import { useId, useRef, useState } from "react";
import { ChevronRight, Upload } from "lucide-react";
import { Button } from "../../components/ui";
import { cn } from "../../lib/utils";
import { ColumnMapForm } from "./ColumnMapForm";
import { formatBytes, type FileProblem } from "./model";
import { FileChip, Footer, Notice } from "./parts";
import type { Source } from "./useImportFlow";

/** Step 1: one drop zone for every file type (the type comes from the
 * file), Quicken's "where is the data file" note, and pasting text behind a
 * link. A refused file shows a plain message from its error code. */
export function FileStep({
  source,
  problem,
  needsColumns,
  columnMap,
  busy,
  onFile,
  onPaste,
  onColumns,
  onReset,
}: {
  source: Source | null;
  problem: FileProblem | null;
  needsColumns: string[] | null;
  columnMap: Record<string, string> | null;
  busy: boolean;
  onFile: (file: File) => void;
  onPaste: (text: string) => void;
  onColumns: (map: Record<string, string>) => void;
  onReset: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [pasting, setPasting] = useState(false);
  const [text, setText] = useState("");
  const pasteId = useId();

  if (source && (problem || needsColumns || busy)) {
    return (
      <div className="space-y-4">
        <FileChip
          name={source.name}
          quicken={source.kind === "quicken"}
          detail={formatBytes(source.size)}
          onReplace={busy || problem ? undefined : onReset}
        />
        {busy && (
          <div role="status" className="space-y-2 text-sm">
            <span>
              Reading the file…
              {source.kind === "quicken" && (
                <span className="text-muted-foreground"> A large Quicken file can take a minute or more.</span>
              )}
            </span>
            <div className="h-2 overflow-hidden rounded-full bg-muted">
              <div className="h-full w-full animate-pulse rounded-full bg-primary/40" />
            </div>
          </div>
        )}
        {problem && (
          <Notice tone="error" heading={problem.title}>
            {problem.advice && <p>{problem.advice}</p>}
            {problem.detail && <p className="mt-1 text-xs text-muted-foreground">{problem.detail}</p>}
          </Notice>
        )}
        {needsColumns && (
          <ColumnMapForm columns={needsColumns} initial={columnMap} busy={busy} onApply={onColumns} />
        )}
        {problem && (
          <Footer>
            <Button onClick={onReset}>Choose another file</Button>
          </Footer>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          const file = e.dataTransfer.files[0];
          if (file) onFile(file);
        }}
        className={cn(
          "rounded-xl border-[1.5px] border-dashed border-border bg-muted/40 px-6 py-10 text-center",
          dragging && "border-primary bg-primary/5",
        )}
      >
        <span className="mb-2 inline-flex h-10 w-10 items-center justify-center rounded-full bg-primary/10 text-primary">
          <Upload aria-hidden className="h-5 w-5" />
        </span>
        <div className="text-[15px] font-semibold">
          Drop a file here, or{" "}
          <button
            type="button"
            className="text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={() => input.current?.click()}
          >
            choose one
          </button>
        </div>
        <p className="mt-1 text-sm text-muted-foreground">
          A Quicken for Mac data file, a QIF file, or a CSV export from your bank or card
        </p>
        <input
          ref={input}
          type="file"
          aria-label="File to import"
          className="sr-only"
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) onFile(file);
            e.target.value = "";
          }}
        />
      </div>

      <details className="group">
        <summary className="flex cursor-pointer list-none items-center gap-2 text-sm font-semibold">
          <ChevronRight aria-hidden className="h-4 w-4 transition-transform group-open:rotate-90" />
          Moving from Quicken for Mac? Here is how to find the data file
        </summary>
        <ol className="ml-5 mt-2 list-decimal space-y-1 pl-5 text-sm">
          <li>
            <strong>Quit Quicken.</strong> A file Quicken has open can be read half-written.
          </li>
          <li>
            In Finder, right-click your <code>.quicken</code> file and choose{" "}
            <strong>Show Package Contents</strong>.
          </li>
          <li>
            Drop the file named <code>data</code> here. It is usually tens of megabytes; nothing in it is
            changed.
          </li>
        </ol>
        <p className="ml-10 mt-2 text-xs text-muted-foreground">
          Quicken for Mac has no QIF export, and its CSV export loses transfers and split lines; the data
          file has everything.
        </p>
      </details>

      <p className="text-sm text-muted-foreground">
        Importing the same file again is always safe: rows already in Purser are skipped.{" "}
        {!pasting && (
          <button type="button" className="text-primary hover:underline" onClick={() => setPasting(true)}>
            Paste QIF or CSV text instead
          </button>
        )}
      </p>

      {pasting && (
        <div className="space-y-2">
          <label htmlFor={pasteId} className="text-sm font-medium">
            QIF or CSV text
          </label>
          <textarea
            id={pasteId}
            value={text}
            onChange={(e) => setText(e.target.value)}
            rows={8}
            placeholder={"!Type:Bank\nD01/05/2026\nT-12.50\nPExample Cafe\n^"}
            className="w-full rounded-md border border-border bg-card p-3 font-mono text-xs shadow-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <Button size="sm" disabled={!text.trim()} onClick={() => onPaste(text)}>
            Use this text
          </Button>
        </div>
      )}
    </div>
  );
}
