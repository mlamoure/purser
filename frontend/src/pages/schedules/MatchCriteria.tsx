/** "How Purser matches it to a transaction": the schedule form's third group
 * (#1622, decision 453). The three criteria a bank transaction must meet, one
 * line each (its text, its amount, its date), and the account's recent bank
 * transactions held to them before anything is saved
 * (`POST /schedules/match-preview`). The server compares and works out every
 * figure shown here: the range the amount option accepts, the estimate and
 * the verdicts. */

import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useId, type ReactNode } from "react";
import type { components } from "../../api/schema";
import { ErrorText, Badge, Button, Input } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney, typographicMinus } from "../../lib/money";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { cn } from "../../lib/utils";
import { selectClass } from "./cadence";

export type PreviewRequest = components["schemas"]["MatchPreviewRequest"];
type Preview = components["schemas"]["MatchPreview"];
type TimingWindow = components["schemas"]["TimingWindowOut"];
type PreviewRow = components["schemas"]["MatchPreviewRow"];
export type BankText = components["schemas"]["BankTextIn"];

export type Criteria = {
  payee_match: "automatic" | "contains" | "equals";
  /** The list of "Contains any of". */
  texts: BankText[];
  /** The one text of "Is exactly". */
  exact_text: string;
  amount_match: "exact" | "within" | "any";
  within_amount: string;
  within_percent: string;
  match_days: number;
};

/** The server's limits (`purser/schedules.py`, `core/matching.py`). */
const MAX_TEXTS = 10;
const MAX_TEXT_LENGTH = 200;
const INSIDE_WORD_MIN = 4;
// The preview asks once typing pauses this long.
const PREVIEW_DEBOUNCE_MS = 300;

export function timingWindowText(window: TimingWindow): string {
  const early = window.early_days;
  const late = window.late_days;
  return [
    early > 0 ? `${early} ${early === 1 ? "day" : "days"} early` : null,
    late > 0 ? `${late} ${late === 1 ? "day" : "days"} late` : null,
  ].filter(Boolean).join(" · ") || "On the due date";
}

const AMOUNT_LABELS: Record<Criteria["amount_match"], string> = {
  exact: "Exactly the amount above",
  within: "The amount above, give or take",
  any: "Any amount",
};

const tooShort = (t: BankText) =>
  t.anywhere &&
  t.text.trim() !== "" &&
  t.text.normalize("NFKD").replace(/[^\p{L}\p{N}]/gu, "").length < INSIDE_WORD_MIN;

/** The texts as they are sent: the chosen mode's, blank ones left out. */
export function criteriaTexts(c: Criteria): BankText[] {
  if (c.payee_match === "automatic") return [];
  const texts = c.payee_match === "equals" ? [{ text: c.exact_text, anywhere: false }] : c.texts;
  return texts.map((t) => ({ ...t, text: t.text.trim() })).filter((t) => t.text !== "");
}

/** What `automatic` is called: a transfer with no payee has no words of its
 * own, so its bank text names the other account. */
const automaticLabel = (transfer: boolean) => (transfer ? "Names the other account" : "Looks like the payee");

/** What is missing before these criteria can be saved. */
export function criteriaProblem(c: Criteria, transfer: boolean): string | null {
  if (c.amount_match === "within" && !c.within_amount.trim() && !c.within_percent.trim())
    return "Enter an amount or a percent to save.";
  if (c.payee_match === "automatic") return null;
  if (criteriaTexts(c).length === 0)
    return `Enter a bank text to save, or choose ${automaticLabel(transfer)}.`;
  if (c.payee_match === "contains" && c.texts.some(tooShort))
    return `A text looked for inside a longer word needs at least four letters or digits.`;
  return null;
}

/** Which criteria a bank transaction does not meet, in words. */
export function verdictText(row: Pick<PreviewRow, "bank_text_agrees" | "amount_agrees" | "date_agrees">): string {
  const differs = [
    row.bank_text_agrees ? null : "bank text",
    row.amount_agrees ? null : "amount",
    row.date_agrees ? null : "date",
  ].filter((word) => word !== null);
  if (differs.length === 0) return "matches";
  if (differs.length === 1) return `${differs[0]} differs`;
  return `${differs.slice(0, -1).join(", ")} and ${differs.at(-1)} differ`;
}

/** The form held against the account's recent bank transactions, following
 * what is typed. `request` is null while there is no date rule to compare
 * with; the last answer stays while the next one loads. */
function useMatchPreview(request: PreviewRequest | null) {
  const draft = request ? JSON.stringify(request) : "";
  const body = useDebouncedValue(draft, PREVIEW_DEBOUNCE_MS);
  const query = useQuery({
    queryKey: ["schedules", "match-preview", body],
    queryFn: async () => {
      const { data, error } = await api.POST("/schedules/match-preview", {
        body: JSON.parse(body) as PreviewRequest,
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    enabled: body !== "",
    placeholderData: keepPreviousData,
  });
  return { query, current: body === draft && !query.isPlaceholderData };
}

/** One criterion: its name at the left, its controls beside it. */
function Criterion({ name, htmlFor, children }: { name: string; htmlFor: string; children: ReactNode }) {
  return (
    <div className="grid gap-x-4 gap-y-1.5 border-b border-border py-4 first:pt-0 sm:grid-cols-[5.5rem_minmax(0,1fr)]">
      <label htmlFor={htmlFor} className="text-sm font-semibold sm:pt-2">
        {name}
      </label>
      <div className="min-w-0 space-y-2">{children}</div>
    </div>
  );
}

const Figure = ({ children }: { children: ReactNode }) => (
  <span className="font-medium tabular-nums text-foreground">{children}</span>
);

/** What the amount option accepts, in figures. */
function AmountResult({
  mode,
  estimated,
  preview,
  currency,
}: {
  mode: Criteria["amount_match"];
  estimated: boolean;
  preview: Preview | undefined;
  currency?: string;
}) {
  if (mode === "any") return <>The amount above is not compared.</>;
  if (!preview) return null;
  if (preview.expected_amount === null)
    return <>{estimated ? "There is no estimate yet, so the amount is not compared." : "Enter the amount above."}</>;
  // The last answer was for Any amount, and the next is on its way.
  if (preview.amount_low === null || preview.amount_high === null) return null;
  const money = (value: string) => typographicMinus(formatMoney(value, { currency }));
  if (preview.amount_low === preview.amount_high)
    return (
      <>
        {estimated ? "Matches the estimate only, now " : "Matches only "}
        <Figure>{money(preview.amount_low)}</Figure>
      </>
    );
  return (
    <>
      {estimated ? "Around the estimate, now " : "Matches "}
      <Figure>
        {money(preview.amount_low)} to {money(preview.amount_high)}
      </Figure>
    </>
  );
}

export default function MatchCriteria({
  value,
  onChange,
  request,
  timingVaries,
  payee,
  transfer,
  estimated,
  currency,
}: {
  value: Criteria;
  onChange: (change: Partial<Criteria>) => void;
  request: PreviewRequest | null;
  timingVaries?: boolean;
  /** The words "Looks like the payee" looks for: the payee, else the memo. */
  payee: string;
  /** A transfer with no payee: its bank text names the other account. */
  transfer: boolean;
  estimated: boolean;
  currency?: string;
}) {
  const id = useId();
  const { query: preview, current } = useMatchPreview(request);
  const window = current ? preview.data?.timing_window : undefined;
  const words = preview.data?.transfer_text;
  const setText = (i: number, change: Partial<BankText>) =>
    onChange({ texts: value.texts.map((t, j) => (j === i ? { ...t, ...change } : t)) });

  return (
    <div>
      <Criterion name="Bank text" htmlFor={`${id}-text`}>
        <select
          id={`${id}-text`}
          className={`${selectClass} w-full sm:w-72`}
          value={value.payee_match}
          onChange={(e) => {
            const payee_match = e.target.value as Criteria["payee_match"];
            onChange({
              payee_match,
              ...(payee_match === "contains" && value.texts.length === 0
                ? { texts: [{ text: "", anywhere: false }] }
                : {}),
            });
          }}
        >
          <option value="automatic">{automaticLabel(transfer)}</option>
          <option value="contains">Contains any of</option>
          <option value="equals">Is exactly</option>
        </select>
        {value.payee_match === "automatic" && !transfer && payee && (
          <p className="break-words text-sm text-muted-foreground">
            The bank's text has the words <Figure>{payee}</Figure>.
          </p>
        )}
        {value.payee_match === "automatic" && transfer && words && (
          <p className="break-words text-sm text-muted-foreground">
            The bank's text has the name <Figure>{words.account_name}</Figure>
            {words.transfer_words ? ", or a word such as payment or transfer." : "."}
          </p>
        )}
        {value.payee_match === "contains" && (
          <>
            <ul className="space-y-2">
              {value.texts.map((t, i) => (
                <li key={i} className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <Input
                    aria-label={`Bank text ${i + 1}`}
                    className="min-w-0 flex-1 sm:max-w-72"
                    maxLength={MAX_TEXT_LENGTH}
                    aria-invalid={tooShort(t) || undefined}
                    value={t.text}
                    onChange={(e) => setText(i, { text: e.target.value })}
                  />
                  <Button
                    type="button"
                    variant="ghost"
                    className="px-3 sm:order-last"
                    aria-label={`Remove bank text ${i + 1}`}
                    onClick={() => onChange({ texts: value.texts.filter((_, j) => j !== i) })}
                  >
                    ✕
                  </Button>
                  <label className="flex w-full items-center gap-2 text-sm sm:w-auto">
                    <input
                      type="checkbox"
                      className="size-4"
                      aria-label={`Also inside a longer word, bank text ${i + 1}`}
                      checked={t.anywhere}
                      onChange={(e) => setText(i, { anywhere: e.target.checked })}
                    />
                    Also inside a longer word
                  </label>
                </li>
              ))}
            </ul>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={value.texts.length >= MAX_TEXTS}
              disabledReason={`A scheduled transaction looks for at most ${MAX_TEXTS} texts.`}
              onClick={() => onChange({ texts: [...value.texts, { text: "", anywhere: false }] })}
            >
              Add text
            </Button>
          </>
        )}
        {value.payee_match === "equals" && (
          <Input
            aria-label="Bank text, exactly"
            className="sm:max-w-md"
            maxLength={MAX_TEXT_LENGTH}
            value={value.exact_text}
            onChange={(e) => onChange({ exact_text: e.target.value })}
          />
        )}
      </Criterion>

      <Criterion name="Amount" htmlFor={`${id}-amount`}>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <select
            id={`${id}-amount`}
            className={`${selectClass} w-full sm:w-72`}
            value={value.amount_match}
            onChange={(e) => onChange({ amount_match: e.target.value as Criteria["amount_match"] })}
          >
            {Object.entries(AMOUNT_LABELS).map(([mode, label]) => (
              <option key={mode} value={mode}>
                {label}
              </option>
            ))}
          </select>
          {value.amount_match === "within" && (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <Input
                aria-label="Give or take, as an amount"
                className="w-24 text-foreground"
                inputMode="decimal"
                placeholder="5.00"
                value={value.within_amount}
                onChange={(e) => onChange({ within_amount: e.target.value })}
              />
              or
              <Input
                aria-label="Give or take, as a percent"
                className="w-20 text-foreground"
                inputMode="decimal"
                placeholder="2"
                value={value.within_percent}
                onChange={(e) => onChange({ within_percent: e.target.value })}
              />
              percent
            </div>
          )}
        </div>
        <p className="text-sm text-muted-foreground" data-testid="amount-result">
          <AmountResult
            mode={value.amount_match}
            estimated={estimated}
            preview={preview.data}
            currency={currency}
          />
        </p>
      </Criterion>

      <Criterion name="Date" htmlFor={`${id}-days`}>
        {timingVaries ? (
          <output id={`${id}-days`} className="text-sm tabular-nums">
            {window ? timingWindowText(window) : "—"}
          </output>
        ) : (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            Within
            <Input
              id={`${id}-days`}
              className="w-16"
              type="number"
              min={0}
              max={5}
              aria-describedby={`${id}-days-unit`}
              value={value.match_days}
              onChange={(e) => onChange({ match_days: Number(e.target.value) })}
            />
            <span id={`${id}-days-unit`}>days of the due date</span>
          </div>
        )}
      </Criterion>

      <PreviewTable query={preview} currency={currency} />
    </div>
  );
}

function PreviewTable({ query, currency }: { query: ReturnType<typeof useMatchPreview>["query"]; currency?: string }) {
  const id = useId();
  const { data, error, isLoading } = query;
  return (
    <section aria-labelledby={id} className="mt-4 rounded-lg border border-border bg-muted/30 p-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h4 id={id} className="font-semibold">
          Recent bank transactions on this account
        </h4>
        {data && data.scanned > 0 && (
          <p role="status" className="font-medium tabular-nums">
            {data.matched} of {data.scanned} match
          </p>
        )}
      </div>
      {error && <ErrorText>{`Could not compare them: ${error.message}`}</ErrorText>}
      {isLoading && (
        <p role="status" className="mt-1 text-muted-foreground">
          Loading bank transactions…
        </p>
      )}
      {data && data.rows.length === 0 && <p className="mt-1 text-muted-foreground">None in the last 180 days.</p>}
      {data && data.rows.length > 0 && (
        <div className="mt-2 max-h-80 overflow-y-auto" role="group" aria-labelledby={id} tabIndex={0}>
          {/* On a phone each transaction is a small block: its date and
              amount, then its text, then the verdict. */}
          <table className="block w-full sm:table">
            <thead className="hidden text-left text-xs text-muted-foreground sm:table-header-group">
              <tr>
                <th scope="col" className="py-1 pr-3 font-normal">Date</th>
                <th scope="col" className="py-1 pr-3 font-normal">Bank text</th>
                <th scope="col" className="py-1 pr-4 text-right font-normal">Amount</th>
                <th scope="col" className="py-1 font-normal">
                  <span className="sr-only">Verdict</span>
                </th>
              </tr>
            </thead>
            <tbody className="block sm:table-row-group">
              {data.rows.map((row) => (
                <tr
                  key={row.transaction_id}
                  className={cn(
                    "grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 border-t border-border py-2 sm:table-row sm:py-0",
                    !row.matches && "text-muted-foreground",
                  )}
                >
                  <td className="whitespace-nowrap sm:border-t sm:border-border sm:py-1.5 sm:pr-3">
                    {formatDate(row.date)}
                  </td>
                  <td className="order-3 col-span-2 min-w-0 break-words sm:border-t sm:border-border sm:py-1.5 sm:pr-3">
                    <BankWords row={row} />
                  </td>
                  <td className="whitespace-nowrap text-right tabular-nums sm:border-t sm:border-border sm:py-1.5 sm:pr-4">
                    {typographicMinus(formatMoney(row.amount, { currency }))}
                  </td>
                  <td className="order-4 col-span-2 sm:border-t sm:border-border sm:py-1.5">
                    {row.matches ? <Badge variant="green">matches</Badge> : verdictText(row)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

/** What the bank wrote: its payee, and its description when that says more. */
function BankWords({ row }: { row: PreviewRow }) {
  const { payee, description } = row;
  if (!payee || !description || payee === description) return <>{payee || description || "no bank text"}</>;
  return (
    <>
      {payee} <span className="text-xs text-muted-foreground">{description}</span>
    </>
  );
}
