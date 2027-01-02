import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import {
  categoryGroup,
  detectKind,
  fileProblem,
  registerAccounts,
  sniffText,
  startingRequest,
  toSend,
  unresolved,
  withQuickenCutoffs,
  withSuggestedOptions,
  type FileProblem,
  type Kind,
  type Preview,
  type Request,
  type Result,
} from "./model";

export type Step = "file" | "accounts" | "categories" | "investments" | "review" | "importing" | "result";

/** The file the person chose (or pasted). A QIF or CSV file travels as its
 * text in every request; a Quicken data file is uploaded again for each
 * preview that needs it and for the commit (spec: no server storage). */
export type Source = {
  kind: Kind;
  name: string;
  size: number;
  text: string | null;
  file: File | null;
};

type Answer = { data?: unknown; error?: unknown; response: Response };

/** The multipart body of a Quicken upload: the file and the request as
 * JSON text. */
function quickenForm(body: { file: unknown; request?: string }): FormData {
  const form = new FormData();
  form.append("file", body.file as Blob, "data");
  if (body.request !== undefined) form.append("request", body.request);
  return form;
}

/** The investment accounts the Investments step lists: those with history. */
export const investmentAccounts = (preview: Preview | null) =>
  (preview?.investments?.accounts ?? []).filter((a) => a.share_changes > 0 || a.cash_lines > 0);

/** The steps a file goes through: Categories only when the file has any,
 * Investments only for a Quicken file whose investment accounts have
 * history. */
export function stepsFor(source: Source | null, preview: Preview | null): Step[] {
  const steps: Step[] = ["file", "accounts"];
  if (!preview || preview.category_details.length > 0) steps.push("categories");
  if (source?.kind === "quicken" && investmentAccounts(preview).length > 0) steps.push("investments");
  steps.push("review");
  return steps;
}

/** The securities the API says still need a symbol under the counted
 * request (`needs_symbol` is set only for an account the request maps),
 * less those the request now gives one. */
export function symbolsNeeded(counted: Preview | null, request: Request | null): string[] {
  const map = request?.investments?.security_map ?? {};
  return (counted?.investments?.securities ?? [])
    .filter((s) => s.needs_symbol && !(map[s.security] ?? "").trim())
    .map((s) => s.security);
}

/** An investment account the request creates: a hand-held holdings
 * account, which only an admin may create (the preview's `requires_admin`).
 * Mapping one to an existing brokerage account is a member's to make. */
export function createsInvestments(preview: Preview | null, request: Request | null): boolean {
  if (!preview || !request) return false;
  return investmentAccounts(preview).some((a) => {
    const target = request.account_map[a.file_account];
    return typeof target === "object" && target !== null;
  });
}

/** The server's sentence as a person reads it: the placeholder name of a
 * file that names no account is "the file's account". */
export const plainRefusal = (message: string) => message.replaceAll("'__default__'", "the file's account");

/** What each step still leaves to the person, under the request as it is
 * now: accounts with no target, categories that cannot be placed,
 * securities without a symbol, and, for a member, an investment account
 * the request still maps (decision 204 (7)). */
export function needsOf(
  base: Preview | null,
  counted: Preview | null,
  request: Request | null,
  admin: boolean,
) {
  if (!base || !request) return { accounts: 0, categories: 0, investments: 0 };
  return {
    accounts: registerAccounts(base).filter((a) => unresolved(a, request.account_map[a.name])).length,
    categories: base.category_details.filter((c) => categoryGroup(c, request, new Set()) === "unplaced").length,
    investments: symbolsNeeded(counted, request).length + (!admin && createsInvestments(base, request) ? 1 : 0),
  };
}

/** State and API calls of the Import page: file → preview → the steps that
 * need the person → Review → one commit → Result. Failures land in
 * `problem` (the file) or `error` (a step, in the server's own words);
 * nothing throws.
 *
 * A Quicken file is previewed twice before the first step: as sent, for the
 * suggested request, then with that request, so every step reads the API's
 * answer for what will be sent (a security's `needs_symbol`, a feed
 * account's `cutoff_check`, `requires_admin`). Review uploads it again only
 * when the person changed the request. A QIF or CSV file is previewed again
 * on each change; only the newest answer is kept, and Import waits while
 * one is pending or failed. */
export function useImportFlow({ admin }: { admin: boolean }) {
  const qc = useQueryClient();
  const [source, setSource] = useState<Source | null>(null);
  const [dateFormat, setDateFormat] = useState("mdy");
  const [columnMap, setColumnMap] = useState<Record<string, string> | null>(null);
  const [needsColumns, setNeedsColumns] = useState<string[] | null>(null);
  const [base, setBase] = useState<Preview | null>(null);
  const [current, setCurrent] = useState<Preview | null>(null);
  const [request, setRequest] = useState<Request | null>(null);
  const [step, setStep] = useState<Step>("file");
  const [result, setResult] = useState<Result | null>(null);
  const [problem, setProblem] = useState<FileProblem | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState(false);
  // A QIF or CSV preview the server refused, and the request it refused:
  // while that is the request, nothing goes on (#1127 review).
  // The step it was made on holds; Back from it is free (#1127 review).
  const [refusal, setRefusal] = useState<{ request: string; message: string; step: Step } | null>(null);
  // The request the current preview counted: an edit after it needs a
  // fresh count (Quicken) before the commit.
  const [counted, setCounted] = useState<string | null>(null);
  // Only the newest preview's answer is used (#1127 review).
  const latest = useRef(0);

  async function send(
    src: Source,
    req: Partial<Request>,
    commit: boolean,
    fmt = dateFormat,
    columns = columnMap,
    known: Preview | null = base,
  ): Promise<Answer> {
    if (src.kind === "quicken") {
      const sent = "account_map" in req ? toSend(req as Request, known) : req;
      const body = { file: src.file as unknown as string, request: JSON.stringify(sent) };
      const path = commit ? "/import/quicken" : "/import/quicken/preview";
      return (await api.POST(path, { body, bodySerializer: quickenForm })) as Answer;
    }
    const body = {
      content: src.text ?? "",
      date_format: fmt,
      ...(src.kind === "csv" && columns ? { column_map: columns } : {}),
      ...req,
    };
    if (src.kind === "csv") {
      return (await api.POST(commit ? "/import/csv" : "/import/csv/preview", {
        body: body as never,
      })) as Answer;
    }
    return (await api.POST(commit ? "/import/qif" : "/import/qif/preview", {
      body: body as never,
    })) as Answer;
  }

  /** The preview of a request, and the request it counted. When a
   * preview suggests a cutoff or a flip for an account the request says
   * nothing of, because its target was only now picked, the request takes the
   * suggestion and is counted again: the page shows it for the person to
   * keep, change or clear, and every count is of the request on screen. */
  async function countOf(
    src: Source,
    req: Request,
    ticket: number,
    fmt = dateFormat,
    columns = columnMap,
    known: Preview | null = base,
  ): Promise<{ answer: Answer; request: Request }> {
    const answer = await send(src, req, false, fmt, columns, known);
    if (answer.error || ticket !== latest.current) return { answer, request: req };
    const request = src.kind === "quicken"
      ? withQuickenCutoffs(req, answer.data as Preview)
      : withSuggestedOptions(req, answer.data as Preview);
    if (request === req) return { answer, request };
    return { answer: await send(src, request, false, fmt, columns, known), request };
  }

  /** The first previews of a file: the suggested request, then its own
   * preview, and the first step that needs the person. `keep` is the
   * person's request from before a date-order change: what still names
   * this file is kept over the suggestion. */
  async function start(src: Source, fmt = dateFormat, columns = columnMap, keep: Request | null = null) {
    setSource(src);
    setBase(null);
    setCurrent(null);
    setRequest(null);
    setResult(null);
    setProblem(null);
    setError(null);
    setNeedsColumns(null);
    setCounted(null);
    setStep("file");
    setBusy(true);
    const ticket = ++latest.current;
    try {
      const first = await send(src, src.kind === "quicken" ? { investments: {} as never } : {}, false, fmt, columns, null);
      if (ticket !== latest.current) return;
      if (first.error) {
        const detail = (first.error as { detail?: { code?: string; columns?: string[] } }).detail;
        if (detail && typeof detail === "object" && detail.code === "csv_layout_unrecognized") {
          setNeedsColumns(detail.columns ?? []);
          return;
        }
        setProblem(fileProblem(first.response.status, first.error, src.kind));
        return;
      }
      const preview = first.data as Preview;
      let req = startingRequest(preview);
      if (keep) {
        const names = new Set(preview.accounts.map((a) => a.name));
        const categories = new Set(preview.category_details.map((c) => c.name));
        req = {
          ...req,
          account_map: {
            ...req.account_map,
            ...Object.fromEntries(Object.entries(keep.account_map).filter(([n]) => names.has(n))),
          },
          category_map: {
            ...req.category_map,
            ...Object.fromEntries(Object.entries(keep.category_map).filter(([n]) => categories.has(n))),
          },
          // The suggested options are for the suggested target: an account
          // whose target is kept has only the options it was left with, and
          // `countOf` asks for that target's when it has none (#1700).
          account_options: {
            ...Object.fromEntries(Object.entries(req.account_options).filter(([n]) => !(n in keep.account_map))),
            ...keep.account_options,
          },
          balance_only_categories: keep.balance_only_categories ?? req.balance_only_categories,
          uncleared_older_than: keep.uncleared_older_than,
        };
      }
      const { answer: second, request: counting } = await countOf(src, req, ticket, fmt, columns, preview);
      if (ticket !== latest.current) return;
      req = counting;
      setBase(preview);
      setRequest(req);
      if (second.error) {
        // The suggestion leaves something to decide that the server refuses
        // as sent: the person decides it on Accounts, told why.
        setRefusal({
          request: JSON.stringify(req),
          message: plainRefusal(errorDetail(second.error)),
          step: "accounts",
        });
        setStep("accounts");
        return;
      }
      setRefusal(null);
      const now = second.data as Preview;
      setCurrent(now);
      setCounted(JSON.stringify(req));
      const needs = needsOf(preview, now, req, admin);
      const memberWithInvestments = !admin && investmentAccounts(preview).length > 0;
      const firstStep: Step =
        needs.accounts > 0 ||
        now.accounts.some((a) => a.cutoff_check && a.cutoff_check.file_balance !== a.cutoff_check.ledger_balance)
          ? "accounts"
          : needs.categories > 0
            ? "categories"
            : needs.investments > 0 || memberWithInvestments
              ? "investments"
              : "review";
      setStep(firstStep);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (ticket === latest.current) setBusy(false);
    }
  }

  /** A chosen or dropped file: its kind from its first bytes and name. */
  async function chooseFile(file: File) {
    const bytes = new Uint8Array(await file.slice(0, 16).arrayBuffer());
    const head = String.fromCharCode(...bytes);
    const kind = detectKind(file.name, head);
    setColumnMap(null);
    const text = kind === "quicken" ? null : await file.text();
    await start({ kind, name: file.name, size: file.size, text, file: kind === "quicken" ? file : null });
  }

  /** Pasted QIF or CSV text. */
  async function pasteText(text: string) {
    setColumnMap(null);
    const kind = sniffText(text);
    await start({ kind, name: kind === "qif" ? "Pasted QIF" : "Pasted CSV", size: text.length, text, file: null });
  }

  /** Another date order: the file is read again; the person's choices that
   * still name its accounts and categories are kept. */
  async function chooseDateFormat(next: string) {
    setDateFormat(next);
    if (source) await start(source, next, columnMap, request);
  }

  async function applyColumnMap(map: Record<string, string>) {
    setColumnMap(map);
    if (source) await start(source, dateFormat, map);
  }

  /** The person changed the request: a QIF or CSV file is previewed again,
   * so every count stays the commit's; a Quicken file waits for Review. */
  async function update(changed: Request) {
    setRequest(changed);
    // A refusal is of the choice before this one: the change answers it.
    setError(null);
    if (!source || source.kind === "quicken") return;
    const ticket = ++latest.current;
    const at = step;
    setPending(true);
    try {
      const { answer, request: next } = await countOf(source, changed, ticket);
      if (ticket !== latest.current) return;
      setRequest(next);
      if (answer.error) {
        setRefusal({ request: JSON.stringify(next), message: plainRefusal(errorDetail(answer.error)), step: at });
      } else {
        setRefusal(null);
        setCurrent(answer.data as Preview);
        setCounted(JSON.stringify(next));
      }
    } catch (e) {
      if (ticket === latest.current)
        setRefusal({ request: JSON.stringify(changed), message: e instanceof Error ? e.message : String(e), step: at });
    } finally {
      if (ticket === latest.current) setPending(false);
    }
  }

  /** Review: a Quicken file is uploaded with the full request when the
   * person changed it since the last count. */
  async function review() {
    if (!source || !request) return;
    if (source.kind !== "quicken" || counted === JSON.stringify(request)) {
      setStep("review");
      return;
    }
    const ticket = ++latest.current;
    setBusy(true);
    setError(null);
    try {
      const { answer, request: next } = await countOf(source, request, ticket);
      if (ticket !== latest.current) return;
      if (answer.error) {
        // At the step the refusal names, when it names something of the
        // file; else where the person asked.
        const message = plainRefusal(errorDetail(answer.error));
        setError(message);
        const named = (names: string[]) => names.some((n) => message.includes(`'${n}'`));
        if (named((base?.accounts ?? []).filter((a) => !a.investment).map((a) => a.name))) setStep("accounts");
        else if (named((base?.category_details ?? []).map((c) => c.name))) setStep("categories");
        else if (named((base?.investments?.securities ?? []).map((x) => x.security))) setStep("investments");
        return;
      }
      setRequest(next);
      setCurrent(answer.data as Preview);
      setCounted(JSON.stringify(next));
      setStep("review");
    } finally {
      if (ticket === latest.current) setBusy(false);
    }
  }

  function goTo(next: Step) {
    setError(null);
    if (next === "review") void review();
    else setStep(next);
  }

  /** The commit: one request. A refusal is the server's own sentence; a
   * connection lost on the way may have left the import done. */
  async function commit() {
    if (!source || !request) return;
    setStep("importing");
    setBusy(true);
    setError(null);
    try {
      const answer = await send(source, request, true);
      if (answer.error) {
        setError(errorDetail(answer.error));
        setStep("review");
        return;
      }
      setResult(answer.data as Result);
      setStep("result");
      await qc.invalidateQueries({ queryKey: ["accounts"] });
      await qc.invalidateQueries({ queryKey: ["categories"] });
    } catch {
      setError(
        "The connection dropped before Purser answered. The import may have gone ahead: running it again adds nothing.",
      );
      setStep("review");
    } finally {
      setBusy(false);
    }
  }

  function reset() {
    latest.current += 1;
    setSource(null);
    setBase(null);
    setCurrent(null);
    setRequest(null);
    setResult(null);
    setProblem(null);
    setError(null);
    setNeedsColumns(null);
    setColumnMap(null);
    setCounted(null);
    setRefusal(null);
    setPending(false);
    setBusy(false);
    setStep("file");
  }

  const stale = source?.kind === "quicken" && step === "review" && counted !== null && counted !== JSON.stringify(request);
  // QIF/CSV: the request on screen is the one the shown numbers counted.
  // While its preview is on its way or was refused, nothing goes on.
  const live = refusal && refusal.request === JSON.stringify(request) ? refusal : null;
  const refused = live?.message ?? null;
  const settled = source?.kind === "quicken" || (!pending && counted === JSON.stringify(request));
  /** Next waits on this step: its change is being counted, or was refused
   * here. A refusal made on a later step does not hold an earlier one. */
  const waitingOn = (s: Step) => source?.kind !== "quicken" && (pending || live?.step === s);

  return {
    source,
    stale,
    pending,
    refused,
    refusedOn: live?.step ?? null,
    settled,
    waitingOn,
    dateFormat,
    columnMap,
    needsColumns,
    base,
    current,
    request,
    step,
    result,
    problem,
    error,
    busy,
    chooseFile,
    pasteText,
    chooseDateFormat,
    applyColumnMap,
    update,
    goTo,
    recount: () => review(),
    commit,
    reset,
  };
}

export type ImportFlowState = ReturnType<typeof useImportFlow>;
