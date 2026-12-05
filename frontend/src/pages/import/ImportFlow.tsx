import { useEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api, errorDetail } from "../../lib/api";
import { categoriesQuery } from "../../lib/names";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { AccountsStep } from "./AccountsStep";
import { CategoriesStep } from "./CategoriesStep";
import { FileStep } from "./FileStep";
import { InvestmentsStep } from "./InvestmentsStep";
import { formatBytes, startingRequest, type AccountOut } from "./model";
import { FileChip, Notice, StepRail, count, n } from "./parts";
import { Importing, ResultStep } from "./ResultStep";
import { ReviewStep } from "./ReviewStep";
import {
  createsInvestments,
  investmentAccounts,
  needsOf,
  stepsFor,
  symbolsNeeded,
  useImportFlow,
  type Step,
} from "./useImportFlow";

const NEXT_LABEL: Record<string, string> = {
  categories: "Next: categories",
  investments: "Next: investments",
  review: "Next: review",
};

/** The Import page's flow (issue #820, #842 item 4, decision 204): one file
 * of any of the three types, the steps that need the person (a step with
 * nothing to decide is passed), Review, one commit, the Result. Mounted on
 * /import and as the first-run wizard's import step (`onDone`). */
export function ImportFlow({ onDone }: { onDone?: () => void }) {
  const admin = useIsAdmin();
  const flow = useImportFlow({ admin });
  const navigate = useNavigate();
  const panel = useRef<HTMLDivElement>(null);
  // Each step's heading takes focus when the step changes, so a screen
  // reader hears where the person is (#1127 review).
  useEffect(() => {
    if (flow.step === "file") return;
    panel.current?.querySelector<HTMLElement>("[data-step-heading]")?.focus();
  }, [flow.step]);
  const categories = useQuery(categoriesQuery);
  const accounts = useQuery({
    queryKey: ["accounts", "import-targets"],
    queryFn: async (): Promise<AccountOut[]> => {
      const { data, error } = await api.GET("/accounts", {
        params: { query: { include_hidden: true, include_closed: true } },
      });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const existing = categories.data ?? [];
  const { source, base, current, request, step } = flow;
  const quicken = source?.kind === "quicken";
  const steps = stepsFor(source, base);
  const needs = needsOf(base, current, request, admin);
  // What Review holds the import on, each with the step it belongs to: the
  // server would refuse the commit otherwise (#1127 review).
  const held: { what: string; step: Step }[] = [];
  if (needs.accounts > 0)
    held.push({ what: `${count(needs.accounts, "account")} of the file still need a target.`, step: "accounts" });
  if (needs.categories > 0)
    held.push({
      what: `${count(needs.categories, "category", "categories")} cannot be placed as named.`,
      step: "categories",
    });
  const symbols = symbolsNeeded(current, request).filter((name) =>
    (current?.investments?.accounts ?? []).some(
      (a) => (a.plan?.needs_symbol ?? []).includes(name) && request?.account_map[a.file_account],
    ),
  );
  if (symbols.length > 0)
    held.push({ what: `${count(symbols.length, "security", "securities")} without a ticker need a symbol.`, step: "investments" });
  if (!admin && (createsInvestments(base, request) || (!flow.stale && current?.investments?.requires_admin)))
    held.push({
      what: "Only an admin can import investment accounts: leave them out, or ask an admin.",
      step: "investments",
    });
  // A member's investment accounts left out (decision 204 (7)): Review and
  // Result say so, and why.
  const leftOutInvestments =
    !admin && request
      ? investmentAccounts(base).filter((a) => request.account_map[a.file_account] === null).map((a) => a.file_account)
      : [];
  const nextAfter = (s: Step): Step => steps[steps.indexOf(s) + 1] ?? "review";
  const before = (s: Step): Step => steps[steps.indexOf(s) - 1] ?? "file";
  const done = onDone ?? (() => navigate("/"));

  const chip =
    source && base && step !== "file" ? (
      <FileChip
        name={source.name}
        quicken={quicken}
        detail={
          quicken && base.file ? (
            `${formatBytes(source.size)} · ${count(base.file.accounts, "account")} · ${count(base.file.transactions, "register row")}`
          ) : (
            <>
              {source.kind.toUpperCase()} · {formatBytes(source.size)} · dates read as{" "}
              <select
                aria-label="Date order"
                className="rounded border border-border bg-card px-1 text-xs"
                value={flow.dateFormat}
                disabled={flow.busy || flow.pending || step === "importing" || step === "result"}
                onChange={(e) => void flow.chooseDateFormat(e.target.value)}
              >
                <option value="mdy">MM/DD/YYYY</option>
                <option value="dmy">DD/MM/YYYY</option>
              </select>
            </>
          )
        }
        onReplace={step === "importing" ? undefined : flow.reset}
      />
    ) : null;

  const warnings = quicken && step === "accounts" ? (base?.warnings ?? []) : [];

  return (
    <div>
      <StepRail
        steps={steps}
        current={step}
        needs={{ accounts: needs.accounts, categories: needs.categories, investments: needs.investments }}
      />
      <div ref={panel} aria-busy={flow.busy || flow.pending} className="space-y-4">
        {chip}
        {warnings.length > 0 && (
          <details className="rounded-md border border-warning/40 bg-warning-soft/60 p-3 text-sm">
            <summary className="cursor-pointer font-semibold">
              {n(warnings.length)} note{warnings.length === 1 ? "" : "s"} from reading the file
            </summary>
            <ul className="mt-2 space-y-1.5">
              {warnings.map((w) => (
                <li key={w.code}>{w.message}</li>
              ))}
            </ul>
          </details>
        )}
        {flow.error && step !== "review" && (
          <Notice tone="error" heading="Purser cannot import this as it is">
            {flow.error}
          </Notice>
        )}
        {flow.refused && step === flow.refusedOn && (
          <Notice tone="error" heading="Purser refused this choice">
            {flow.refused} Change it to go on.
          </Notice>
        )}

        {step === "file" && (
          <FileStep
            source={source}
            problem={flow.problem}
            needsColumns={flow.needsColumns}
            columnMap={flow.columnMap}
            busy={flow.busy}
            onFile={(f) => void flow.chooseFile(f)}
            onPaste={(t) => void flow.pasteText(t)}
            onColumns={(m) => void flow.applyColumnMap(m)}
            onReset={flow.reset}
          />
        )}
        {step === "accounts" && base && request && (
          <AccountsStep
            preview={base}
            current={current}
            request={request}
            accounts={accounts.data ?? []}
            quicken={quicken}
            busy={flow.busy}
            waiting={flow.waitingOn("accounts")}
            onChange={(r) => void flow.update(r)}
            onBack={flow.reset}
            onNext={() => flow.goTo(nextAfter("accounts"))}
            nextLabel={NEXT_LABEL[nextAfter("accounts")]}
          />
        )}
        {step === "categories" && base && request && (
          <CategoriesStep
            categories={base.category_details}
            request={request}
            existing={existing}
            quicken={quicken}
            busy={flow.busy}
            waiting={flow.waitingOn("categories")}
            onChange={(r) => void flow.update(r)}
            onBack={() => flow.goTo(before("categories"))}
            onNext={() => flow.goTo(nextAfter("categories"))}
            nextLabel={NEXT_LABEL[nextAfter("categories")]}
          />
        )}
        {step === "investments" && base && request && (
          <InvestmentsStep
            preview={base}
            current={current}
            request={request}
            accounts={accounts.data ?? []}
            admin={admin}
            busy={flow.busy}
            onChange={(r) => void flow.update(r)}
            onBack={() => flow.goTo(before("investments"))}
            onNext={() => flow.goTo("review")}
          />
        )}
        {step === "review" && current && request && (
          <ReviewStep
            preview={current}
            request={request}
            accounts={accounts.data ?? []}
            quicken={quicken}
            defaultBefore={base ? (startingRequest(base).uncleared_older_than?.before ?? null) : null}
            stale={flow.stale}
            pending={flow.pending || !flow.settled}
            held={held}
            leftOut={leftOutInvestments}
            busy={flow.busy}
            error={flow.refused ?? flow.error}
            onChange={(r) => void flow.update(r)}
            onRecount={() => void flow.recount()}
            onGoTo={flow.goTo}
            onBack={() => flow.goTo(before("review"))}
            onImport={() => void flow.commit()}
            onDone={onDone}
            onReplace={flow.reset}
          />
        )}
        {step === "importing" && <Importing rows={current?.new_transactions ?? 0} />}
        {step === "result" && flow.result && (
          <ResultStep
            result={flow.result}
            accounts={accounts.data ?? []}
            leftOut={leftOutInvestments}
            onDone={done}
            doneLabel={onDone ? "Done" : "Go to Overview"}
            onAnother={flow.reset}
          />
        )}
      </div>
    </div>
  );
}
