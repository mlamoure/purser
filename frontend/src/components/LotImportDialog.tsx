import { Fragment, useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { useLedgerToday } from "../lib/clock";
import { formatDate } from "../lib/dates";
import { selectClass } from "../pages/import/model";
import { fmtQuantity } from "../pages/Positions";
import { DateInput } from "./DateInput";
import { Segmented } from "./Segmented";
import { Button, Input, Label, Table, Td, Th } from "./ui";

type CaptureOut = components["schemas"]["CaptureOut"];
type SymbolPlan = components["schemas"]["SymbolPlanOut"];
/** "detect": the server reads the order of slashed dates from the file. */
type DateOrder = "detect" | "mdy" | "dmy";

/** The last column mapping per account, in this browser only (#1324,
 * adopted answer 2): no presets on the server, no built-in broker layouts. */
export const LOT_IMPORT_KEY = "purser.lotImport";

type Remembered = { column_map?: Record<string, string> };

function readRemembered(accountId: string): Remembered {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(`${LOT_IMPORT_KEY}.${accountId}`) ?? "{}");
    return parsed && typeof parsed === "object" ? (parsed as Remembered) : {};
  } catch {
    return {};
  }
}

function remember(accountId: string, value: Remembered): void {
  try {
    window.localStorage.setItem(`${LOT_IMPORT_KEY}.${accountId}`, JSON.stringify(value));
  } catch {
    // Storage unavailable: the mapping lasts for this visit.
  }
}

/** The file's fields, in the server's names (`core/lot_csv.FIELDS`). */
const FIELDS: readonly (readonly [string, string])[] = [
  ["symbol", "Symbol"],
  ["acquired_on", "Acquired"],
  ["quantity", "Shares"],
  ["cost_basis", "Total cost"],
  ["basis_per_share", "Cost per share"],
  ["sold_on", "Sold"],
  ["proceeds", "Proceeds"],
  ["term", "Term"],
  ["wash_sale_adjustment", "Wash sale"],
  ["external_ref", "Lot ID"],
  ["plan", "Plan"],
  ["acquisition", "Acquisition"],
];

const DATE_OPTIONS = [
  { value: "detect", label: "Detect" },
  { value: "mdy", label: "MM/DD/YYYY" },
  { value: "dmy", label: "DD/MM/YYYY" },
] as const;

const ADDED = new Set(["new_lot"]);
const CLOSED = new Set(["closed_lot", "closed_record"]);
const UPDATED = new Set(["fill_basis", "replace_basis", "assign_ref", "assign_plan"]);

/** The server's cap on a file's text (`LotImportBody.content`). A file of
 * more bytes may hold fewer characters; this errs on the side of asking for
 * a split, before the file is read. */
const MAX_CHARACTERS = 5_000_000;

const LABELS: Record<string, string> = Object.fromEntries(FIELDS);

/** "Symbol, Acquired and Shares". */
const listed = (fields: string[]) => {
  const names = fields.map((field) => LABELS[field] ?? field);
  return names.length > 1 ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}` : names.join("");
};

const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

/** What one import asks the server for; the file travels as its text. */
type Request = {
  content: string;
  dateOrder: DateOrder;
  asOf: string; // "" = the server's default, the ledger day
  partial: boolean;
  columnMap: Record<string, string> | null;
  symbol: string;
};

/** The file's columns as the server read them (`columns_not_found`). */
type Columns = { missing: string[]; columns: string[]; detected: Record<string, string> };

type Problem =
  | ({ kind: "columns" } & Columns)
  | { kind: "dates" }
  | { kind: "message"; heading: string | null; message: string };

/** A 422 or 409 detail: the import's own shape, or a plain message. */
type Detail = {
  code?: string; message?: string; row?: number | null; column?: string | null;
  missing?: string[]; columns?: string[]; detected?: Record<string, string>;
};

function detailOf(error: unknown): Detail | null {
  if (error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail: unknown }).detail;
    if (detail && typeof detail === "object" && !Array.isArray(detail)) return detail as Detail;
  }
  return null;
}

function problemOf(error: unknown): Problem {
  const detail = detailOf(error);
  if (detail?.code === "columns_not_found") {
    return { kind: "columns", missing: detail.missing ?? [], columns: detail.columns ?? [], detected: detail.detected ?? {} };
  }
  if (detail?.code === "date_order_unknown") return { kind: "dates" };
  if (detail?.code === "unreadable_file" && detail.row != null) {
    // The message starts with where; the heading says it once.
    const message = (detail.message ?? "").replace(/^row \d+(, column '[^']*')?: /, "");
    return { kind: "message", heading: detail.column ? `Row ${detail.row}, ${detail.column}` : `Row ${detail.row}`, message };
  }
  return { kind: "message", heading: null, message: detail?.message ?? errorDetail(error) };
}

const body = (req: Request) => ({
  content: req.content,
  ...(req.dateOrder !== "detect" ? { date_format: req.dateOrder } : {}),
  basis_policy: "keep" as const,
  ...(req.asOf ? { as_of: req.asOf } : {}),
  ...(req.partial ? { completeness: "partial" as const } : {}),
  ...(req.columnMap ? { column_map: req.columnMap } : {}),
  ...(req.symbol ? { symbol: req.symbol } : {}),
});

const count = (plan: SymbolPlan, kinds: Set<string>) => plan.changes.filter((c) => kinds.has(c.kind)).length;

/** The reads an import can change. */
const IMPORT_READS = [
  "holdings-portfolio", "holdings-summary", "positions", "position-lots", "lots", "lot", "realized-gains",
  "investment-performance", "tax-summary", "tax-sales", "tax-unsold",
] as const;

/** "Import lots" (#625, #1324 E2): a broker's lot CSV for one account. The
 * browser reads the file and sends its text; the server reads it, plans the
 * capture and answers with the figures shown here (decision 367). Columns
 * the server cannot find are mapped here, a file of one holding is given
 * its symbol, and the column mapping is remembered per account in this
 * browser. The order of slashed dates is the server's to read from the
 * file unless the person picks one. A commit sends the preview's plan hash. */
export function LotImportDialog({ accountId, symbol, trigger, onClose }: {
  accountId: string;
  /** The holding the dialog was opened from: the symbol offered for a file
   * with no symbol column. */
  symbol?: string;
  /** Where focus returns when the dialog closes. */
  trigger?: HTMLElement | null;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const fileId = useId();
  const partialId = useId();
  const asOfId = useId();
  const refusalId = useId();
  const queryClient = useQueryClient();
  const today = useLedgerToday();
  const [stored] = useState(() => readRemembered(accountId));
  const [req, setReq] = useState<Request>({
    content: "", dateOrder: "detect", asOf: "", partial: false, columnMap: null, symbol: "",
  });
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<CaptureOut | null>(null);
  const [problem, setProblem] = useState<Problem | null>(null);
  const [columns, setColumns] = useState<Columns | null>(null);
  const [mapping, setMapping] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [done, setDone] = useState<CaptureOut | null>(null);
  // Only the latest request's answer is shown: an earlier one arriving late
  // (another file picked, an option changed) is dropped.
  const latest = useRef(0);
  const dates = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    // The file does not say the date order: the person picks it.
    if (problem?.kind === "dates") dates.current?.querySelectorAll("button")[1]?.focus();
  }, [problem]);

  useEffect(() => {
    const panel = dialog.current;
    if (!panel) return;
    panel.showModal();
    return () => {
      panel.close();
      if (trigger?.isConnected) trigger.focus();
    };
  }, [trigger]);

  const run = async (next: Request) => {
    const asked = ++latest.current;
    setReq(next);
    setBusy(true);
    setPreview(null);
    setProblem(null);
    const { data, error } = await api.POST("/accounts/{account_id}/lot-imports", {
      params: { path: { account_id: accountId } },
      body: { ...body(next), dry_run: true, skip_conflicts: false },
    });
    if (asked !== latest.current) return;
    setBusy(false);
    if (error || !data) {
      const found = problemOf(error);
      if (found.kind === "columns") {
        setColumns({ missing: found.missing, columns: found.columns, detected: found.detected });
        setMapping(true);
      }
      setProblem(found);
      return;
    }
    setMapping(false);
    setPreview(data);
    if (next.columnMap) remember(accountId, { column_map: next.columnMap });
  };

  const change = (patch: Partial<Request>) => {
    setNotice(null);
    if (req.content) void run({ ...req, ...patch });
    else setReq({ ...req, ...patch });
  };

  const pick = async (file: File | undefined) => {
    if (!file) return;
    latest.current += 1;
    setNotice(null);
    setDone(null);
    setColumns(null);
    setMapping(false);
    setPreview(null);
    if (file.size > MAX_CHARACTERS) {
      setReq({ ...req, content: "" });
      setBusy(false);
      setProblem({ kind: "message", heading: null, message: "This file is too large to import at once. Split it by symbol." });
      return;
    }
    await run({ ...req, content: await file.text(), columnMap: null, symbol: "" });
  };

  const commit = async (skipConflicts: boolean) => {
    if (!preview) return;
    setNotice(null);
    setBusy(true);
    const asked = ++latest.current;
    const { data, error } = await api.POST("/accounts/{account_id}/lot-imports", {
      params: { path: { account_id: accountId } },
      body: { ...body(req), dry_run: false, expect_hash: preview.plan_hash, skip_conflicts: skipConflicts },
    });
    if (asked !== latest.current) return;
    setBusy(false);
    if (error || !data) {
      if (detailOf(error)?.code === "preview_stale") {
        setNotice("Changed since the preview. Check it again.");
        await run(req);
        return;
      }
      setProblem(problemOf(error));
      return;
    }
    setDone(data);
    await Promise.all(IMPORT_READS.map((key) => queryClient.invalidateQueries({ queryKey: [key] })));
  };

  const symbolOnly = problem?.kind === "columns" && !req.columnMap
    && problem.missing.length === 1 && problem.missing[0] === "symbol";
  const clean = preview ? preview.symbols.filter((s) => s.conflicts.length === 0).length : 0;
  const hasRefusals = preview?.symbols.some((s) => s.conflicts.length > 0);
  const stale = preview ? preview.symbols.filter((s) => s.stale) : [];
  const recounts = preview ? preview.symbols.flatMap((s) => s.changes
    .filter((c) => c.kind === "recount" && c.quantity != null)
    .map((c) => `${s.symbol}: shares set to ${fmtQuantity(c.quantity!)}`)) : [];
  const closedDone = done
    ? done.symbols.filter((s) => !done.skipped_symbols.includes(s.symbol)).reduce((n, s) => n + count(s, CLOSED), 0)
    : 0;

  return (
    <dialog
      ref={dialog}
      aria-labelledby={heading}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      className="m-auto w-[calc(100%-2rem)] max-w-2xl rounded-lg border border-border bg-card p-0 text-card-foreground shadow-lg backdrop:bg-foreground/40"
    >
      <div className="space-y-4 p-4 sm:p-5" aria-busy={busy || undefined}>
        <header className="flex items-start justify-between gap-3">
          <h2 id={heading} className="text-lg font-semibold">Import lots</h2>
          <Button type="button" variant="ghost" className="min-h-11 shrink-0 px-2" onClick={onClose}>
            <X aria-hidden="true" className="size-4" /> Close
          </Button>
        </header>

        {done ? (
          <>
            <p role="status" className="text-sm">
              {done.retry
                ? `Imported before, as of ${formatDate(done.as_of)}. Nothing changed.`
                : `Imported: ${plural(done.created_lots.length, "new lot")}${closedDone ? ` and ${plural(closedDone, "closed lot")}` : ""}, as of ${formatDate(done.as_of)}.`}
              {done.skipped_symbols.length > 0 && ` Skipped ${done.skipped_symbols.join(", ")}.`}
            </p>
            <Button type="button" onClick={onClose}>Done</Button>
          </>
        ) : (
          <>
            <div className="flex flex-wrap items-end gap-x-5 gap-y-3">
              <div className="space-y-1">
                <Label htmlFor={fileId} className="text-xs">File</Label>
                <Input id={fileId} type="file" accept=".csv,text/csv" className="h-auto py-1.5"
                  onChange={(event) => void pick(event.target.files?.[0])} />
              </div>
              <span ref={dates} className="flex items-center gap-2 text-xs text-muted-foreground">
                Dates
                <Segmented label="Dates" options={DATE_OPTIONS} value={req.dateOrder}
                  onChange={(dateOrder) => change({ dateOrder })} />
              </span>
              <span className="flex items-center gap-2">
                <Label htmlFor={asOfId} className="text-xs font-normal text-muted-foreground">As of</Label>
                <DateInput id={asOfId} value={req.asOf || today} max={today}
                  onCommit={(asOf) => change({ asOf: asOf === today ? "" : asOf })}
                  className="h-8 w-auto bg-background" />
              </span>
              <span className="flex items-center gap-2 text-sm">
                <input id={partialId} type="checkbox" checked={req.partial}
                  onChange={(event) => change({ partial: event.target.checked })} />
                <Label htmlFor={partialId} className="text-xs font-normal">Some lots only</Label>
              </span>
            </div>
            <p role="status" className="text-sm text-muted-foreground empty:hidden">
              {busy ? "Reading…" : preview
                ? preview.retry
                  ? `Imported before, as of ${formatDate(preview.as_of)}. Nothing to change.`
                  : `Lots as of ${formatDate(preview.as_of)}`
                : null}
            </p>

            {notice && <p role="alert" className="text-sm text-warning">{notice}</p>}
            {problem?.kind === "dates" && (
              <p role="alert" className="text-sm text-destructive">Pick the date order: MM/DD or DD/MM.</p>
            )}
            {problem?.kind === "message" && (
              <p role="alert" className="text-sm text-destructive">
                {problem.heading && <span className="font-medium">{problem.heading}: </span>}
                {problem.message}
              </p>
            )}

            {symbolOnly ? (
              <SymbolForm initial={symbol ?? ""} busy={busy} onApply={(one) => void run({ ...req, symbol: one })} />
            ) : mapping && columns ? (
              <ColumnsForm
                file={columns}
                initial={req.columnMap}
                remembered={stored.column_map ?? null}
                symbol={req.columnMap ? req.symbol : (req.symbol || symbol || "")}
                busy={busy}
                onApply={(columnMap, symbol) => void run({ ...req, columnMap, symbol })}
              />
            ) : null}

            {preview && (
              <div className="space-y-3">
                {preview.retry ? null : (
                  <>
                    <Table aria-label="Preview" scrollLabel="Preview, scrollable">
                      <thead>
                        <tr>
                          <Th>Holding</Th>
                          <Th className="text-right">Added</Th>
                          <Th className="text-right">Closed</Th>
                          <Th className="text-right">Updated</Th>
                          <Th className="text-right">Unchanged</Th>
                          <Th className="text-right">Refused</Th>
                        </tr>
                      </thead>
                      <tbody>
                        {preview.symbols.map((s, index) => {
                          const reasons = s.conflicts.length > 0 ? `${refusalId}-${index}` : undefined;
                          return (
                            <Fragment key={s.symbol}>
                              <tr>
                                <Th scope="row" aria-describedby={reasons} className="font-mono font-normal text-foreground">
                                  {s.symbol}
                                </Th>
                                <Td className="text-right tabular-nums">{count(s, ADDED)}</Td>
                                <Td className="text-right tabular-nums">{count(s, CLOSED)}</Td>
                                <Td className="text-right tabular-nums">{count(s, UPDATED)}</Td>
                                <Td className="text-right tabular-nums">{s.unchanged}</Td>
                                <Td className={reasons ? "text-right tabular-nums text-destructive" : "text-right tabular-nums"}>
                                  {s.conflicts.length}
                                </Td>
                              </tr>
                              {reasons && (
                                <tr>
                                  <Td colSpan={6}>
                                    <ul id={reasons} className="list-disc space-y-1 pl-5">
                                      {s.conflicts.map((c, i) => <li key={i}>{c.message ?? c.kind}</li>)}
                                    </ul>
                                  </Td>
                                </tr>
                              )}
                            </Fragment>
                          );
                        })}
                      </tbody>
                    </Table>
                    {recounts.map((line) => <p key={line} className="text-sm">{line}</p>)}
                    {stale.map((s) => (
                      <p key={s.symbol} className="text-xs text-muted-foreground">
                        {s.symbol}: open lots older than the capture of {formatDate(s.latest_capture_as_of)}, not applied.
                      </p>
                    ))}
                    {preview.repeat_of && <p className="text-xs text-muted-foreground">Same lots as before.</p>}
                  </>
                )}
                <div className="flex flex-wrap gap-2">
                  {!preview.retry && !hasRefusals && (
                    <Button type="button" disabled={busy} onClick={() => void commit(false)}>Import</Button>
                  )}
                  {!preview.retry && hasRefusals && clean > 0 && (
                    <Button type="button" disabled={busy} onClick={() => void commit(true)}>Import the rest</Button>
                  )}
                  {req.columnMap && columns && !mapping && (
                    <Button type="button" variant="outline" onClick={() => setMapping(true)}>Change columns</Button>
                  )}
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </dialog>
  );
}

/** A file of one holding: the symbol every row is of. */
function SymbolForm({ initial, busy, onApply }: { initial: string; busy: boolean; onApply: (symbol: string) => void }) {
  const id = useId();
  const [symbol, setSymbol] = useState(initial);
  const value = symbol.trim().toUpperCase();
  return (
    <form className="flex flex-wrap items-end gap-2 rounded-md border border-border p-3"
      onSubmit={(event) => { event.preventDefault(); if (value) onApply(value); }}>
      <div className="space-y-1">
        <Label htmlFor={id} className="text-xs">Symbol</Label>
        <Input id={id} value={symbol} onChange={(event) => setSymbol(event.target.value)} className="h-8 w-32 font-mono" />
      </div>
      <Button type="submit" size="sm" disabled={busy || !value}>Preview</Button>
      <p className="w-full text-xs text-muted-foreground">No symbol column.</p>
    </form>
  );
}

/** The columns the server could not find: which of the file's columns holds
 * which field, the ones it found chosen already. Acquired and Shares are
 * needed, and a symbol column or one symbol for every row. Only the fields
 * the person chose differently go in the map, which the server lays over
 * the columns it finds. */
function ColumnsForm({ file, initial, remembered, symbol: initialSymbol, busy, onApply }: {
  file: Columns;
  /** This file's map, when one was sent. */
  initial: Record<string, string> | null;
  /** The account's last map, for the fields the server did not find. */
  remembered: Record<string, string> | null;
  symbol: string;
  busy: boolean;
  onApply: (columnMap: Record<string, string>, symbol: string) => void;
}) {
  const id = useId();
  const options = [...new Set(file.columns)];
  const [sel, setSel] = useState<Record<string, string>>(() => {
    const usable = (map: Record<string, string> | null) =>
      Object.fromEntries(Object.entries(map ?? {}).filter(([, column]) => options.includes(column)));
    const chosen = { ...usable(remembered), ...file.detected, ...usable(initial) };
    return Object.fromEntries(FIELDS.map(([field]) => [field, chosen[field] ?? ""]));
  });
  const [symbol, setSymbol] = useState(initialSymbol);
  const one = symbol.trim().toUpperCase();
  const ready = !!sel.acquired_on && !!sel.quantity && (!!sel.symbol || !!one);
  const asked = file.missing.filter((field) => field !== "symbol" || !one);
  return (
    <div role="group" aria-label="Columns" className="space-y-3 rounded-md border border-border p-3">
      <p className="text-sm font-medium">Choose the columns for {listed(asked.length ? asked : file.missing)}.</p>
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        {FIELDS.map(([field, label]) => (
          <div key={field} className="space-y-1">
            <Label className="text-xs" htmlFor={`${id}-${field}`}>{label}</Label>
            <select id={`${id}-${field}`} className={selectClass} value={sel[field]}
              aria-required={field === "acquired_on" || field === "quantity" || undefined}
              onChange={(event) => setSel((current) => ({ ...current, [field]: event.target.value }))}>
              <option value="">—</option>
              {options.map((column) => <option key={column} value={column}>{column}</option>)}
            </select>
          </div>
        ))}
        {!sel.symbol && (
          <div className="space-y-1">
            <Label className="text-xs" htmlFor={`${id}-one`}>One symbol</Label>
            <Input id={`${id}-one`} value={symbol} onChange={(event) => setSymbol(event.target.value)} className="h-8 font-mono" />
          </div>
        )}
      </div>
      <Button type="button" size="sm" disabled={busy || !ready}
        onClick={() => onApply(
          Object.fromEntries(Object.entries(sel).filter(([field, column]) => column && column !== file.detected[field])),
          sel.symbol ? "" : one,
        )}>
        Preview
      </Button>
    </div>
  );
}
