/** How much a scheduled transaction plans (#1900, decision 506): Amount,
 * Estimate from, and the next three payments those choices would plan. The
 * server lists the choices and the fields under each
 * (`GET /schedules/amount-form`) and works out the payments
 * (`POST /schedules/next-payments`); this file only draws them. */

import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useId, type ReactNode } from "react";
import type { components } from "../../api/schema";
import { EstimatedAmount } from "../../components/EstimatedAmount";
import { toUnits } from "../../components/SplitEditor";
import { Button, ErrorText, Input, Label } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneyEditText, typographicMinus } from "../../lib/money";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import { cn } from "../../lib/utils";
import { selectClass } from "./cadence";

export type AmountForm = components["schemas"]["AmountForm"];
type AmountChoice = components["schemas"]["AmountChoiceOut"];
type EstimateChoice = components["schemas"]["EstimateChoiceOut"];
export type NextPaymentsRequest = components["schemas"]["ScheduleFormRequest"];
type Field = AmountChoice["fields"][number];

/** The server's limit (`amount_choice.MAX_COUNT`). */
const MAX_COUNT = 24;
const PREVIEW_DEBOUNCE_MS = 300;

/** The values as the person sees them: numbers as typed. */
export type AmountValues = {
  kind: AmountForm["kind"];
  amount_from: AmountChoice["value"];
  estimate_from: EstimateChoice["value"] | null;
  /** Null until typed: the chosen estimate's own default. */
  estimate_count: string | null;
  amount: string;
  statement_close_day: string;
};

const text = (value: number | null | undefined) => (value == null ? "" : String(value));

/** A typed amount the server can read, null while it is not one yet ("-"). */
const typed = (value: string) => (toUnits(value) === null ? null : value.trim());

/** What the form starts at. An amount typed before the other account changed
 * stays, with the sign the new kind asks for. */
export function startValues(form: AmountForm, before?: AmountValues): AmountValues {
  const { values } = form;
  let amount = values.amount ? moneyEditText(values.amount) : "";
  if (before?.amount.trim() && !amount) {
    const size = before.amount.trim().replace(/^[-−]/, "");
    if (form.kind === "card_payment") amount = size;
    else amount = before.kind === "card_payment" ? `-${size}` : before.amount;
  }
  return {
    kind: form.kind,
    amount_from: values.amount_from,
    estimate_from: values.estimate_from,
    estimate_count: values.estimate_count === null ? null : text(values.estimate_count),
    amount,
    statement_close_day: text(values.statement_close_day),
  };
}

/** The chosen Amount and Estimate from, and the fields they show in order. */
export function chosen(form: AmountForm, values: AmountValues) {
  const amount = form.amount_from.choices.find((c) => c.value === values.amount_from) ?? form.amount_from.choices[0];
  const asksEstimate =
    amount.fields.includes("estimate_from") &&
    !(amount.estimate_from_when_amount_empty && values.amount.trim() !== "");
  // The day as it would be saved: a choice without the field leaves the card's.
  const day = amount.fields.includes("statement_close_day")
    ? values.statement_close_day.trim()
    : text(form.values.statement_close_day);
  const choices = (!day && amount.estimate_choices_without_close_day) || amount.estimate_choices;
  const estimate = asksEstimate
    ? (choices.find((c) => c.value === values.estimate_from) ??
      choices.find((c) => c.value === "average") ??
      choices[0])
    : undefined;
  const fields: Field[] = [
    ...amount.fields.filter((f) => f !== "estimate_from" || asksEstimate),
    ...(estimate?.fields ?? []),
  ];
  const count = values.estimate_count ?? text(estimate?.count_default);
  return { amount, choices, estimate, fields, count };
}

const between = (value: string, low: number, high: number) =>
  /^\d+$/.test(value.trim()) && Number(value) >= low && Number(value) <= high;

/** The one thing to say about why these values cannot be saved yet. */
export function amountProblem(form: AmountForm, values: AmountValues, hasLines: boolean): string | null {
  const { amount, estimate, fields, count } = chosen(form, values);
  const needed = amount.amount_required || estimate?.fields.includes("amount");
  // A fixed amount left empty on a split is its lines' total.
  if (needed && !typed(values.amount) && !(hasLines && amount.value === "fixed" && !values.amount.trim()))
    return "Enter the amount to save.";
  if (values.amount.trim() && !typed(values.amount) && (fields.includes("amount") || fields.includes("first_amount")))
    return "Enter the amount as a number to save.";
  if (fields.includes("estimate_count") && !between(count, 1, MAX_COUNT))
    return `Enter a number from 1 to ${MAX_COUNT} to average.`;
  if (
    fields.includes("statement_close_day") &&
    values.statement_close_day.trim() &&
    !between(values.statement_close_day, 1, 31)
  )
    return "Enter a day from 1 to 31 for the statement.";
  return null;
}

/** What a save, or a read of the form as it stands, sends. */
export function amountBody(form: AmountForm, values: AmountValues) {
  const { amount, estimate, fields, count } = chosen(form, values);
  const day = values.statement_close_day.trim() ? Number(values.statement_close_day) : null;
  return {
    amount_from: amount.value,
    ...(estimate ? { estimate_from: estimate.value } : {}),
    ...(fields.includes("estimate_count") && between(count, 1, MAX_COUNT)
      ? { estimate_count: Number(count) }
      : {}),
    ...(fields.includes("amount") || fields.includes("first_amount") ? { amount: typed(values.amount) } : {}),
    // The card's own setting: sent only when it was changed here.
    ...(fields.includes("statement_close_day") &&
    day !== form.values.statement_close_day &&
    (day === null || between(values.statement_close_day, 1, 31))
      ? { statement_close_day: day }
      : {}),
  };
}

/** The choices for a schedule that pays `counterparty` (null = a bill). */
export function useAmountForm(counterparty: string | null, scheduleId?: string) {
  return useQuery({
    queryKey: ["schedules", "amount-form", counterparty, scheduleId ?? null],
    queryFn: async () => {
      const { data, error } = await api.GET("/schedules/amount-form", {
        params: {
          query: {
            ...(counterparty ? { counterparty_account: counterparty } : {}),
            ...(scheduleId ? { schedule_id: scheduleId } : {}),
          },
        },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
  });
}

/** The payments the form would plan, following what is typed. The last
 * answer stays, dimmed, while the next one loads. */
export function useNextPayments(request: NextPaymentsRequest | null) {
  const draft = request ? JSON.stringify(request) : "";
  const body = useDebouncedValue(draft, PREVIEW_DEBOUNCE_MS);
  const query = useQuery({
    queryKey: ["schedules", "next-payments", body],
    queryFn: async () => {
      const { data, error } = await api.POST("/schedules/next-payments", {
        body: JSON.parse(body) as NextPaymentsRequest,
      });
      if (error) throw new Error(errorDetail(error));
      return data!.payments;
    },
    enabled: body !== "",
    placeholderData: keepPreviousData,
  });
  return { query, current: body === draft && !query.isPlaceholderData };
}

const Help = ({ id, children }: { id?: string; children: ReactNode }) => (
  <p id={id} className="mt-1 text-xs text-muted-foreground">
    {children}
  </p>
);

export default function AmountFields({
  form,
  values,
  onChange,
}: {
  form: AmountForm;
  values: AmountValues;
  onChange: (change: Partial<AmountValues>) => void;
}) {
  const id = useId();
  const { amount, choices, estimate, fields, count } = chosen(form, values);
  const day = form.statement_close_day;

  const choose = (value: AmountChoice["value"]) => {
    // A minimum due is not the amount another choice was typed for, nor the
    // other way round.
    const apart = (value === "minimum_due") !== (values.amount_from === "minimum_due");
    const saved = value === form.values.amount_from && form.values.amount;
    onChange({
      amount_from: value,
      ...(apart ? { amount: saved ? moneyEditText(saved) : "" } : {}),
    });
  };
  const amountInput = (label: string, name: string | undefined, help: string | null | undefined) => (
    <div>
      <Label htmlFor={`${id}-amount`}>{label}</Label>
      <Input
        id={`${id}-amount`}
        // "Amount" names the choice above; this one is told apart by it.
        aria-label={name}
        aria-describedby={help ? `${id}-amount-help` : undefined}
        inputMode="text"
        value={values.amount}
        placeholder={form.kind === "card_payment" ? "150.00" : "-150.00"}
        onChange={(e) => onChange({ amount: e.target.value })}
      />
      {help && <Help id={`${id}-amount-help`}>{help}</Help>}
    </div>
  );
  const draw: Record<Exclude<Field, "estimate_count">, () => ReactNode> = {
    statement_close_day: () =>
      day && (
        <div>
          <Label htmlFor={`${id}-day`}>{day.label}</Label>
          <Input
            id={`${id}-day`}
            className="w-20"
            inputMode="numeric"
            aria-describedby={values.statement_close_day ? undefined : `${id}-day-help`}
            value={values.statement_close_day}
            onChange={(e) => onChange({ statement_close_day: e.target.value })}
          />
          {!values.statement_close_day.trim() && (
            <>
              {day.suggested != null && (
                <div className="mt-2 flex flex-wrap items-center gap-2 text-sm">
                  <span>{day.suggestion}</span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => onChange({ statement_close_day: text(day.suggested) })}
                  >
                    Use day {day.suggested}
                  </Button>
                </div>
              )}
              <Help id={`${id}-day-help`}>{day.without}</Help>
            </>
          )}
        </div>
      ),
    amount: () =>
      estimate?.fields.includes("amount")
        ? amountInput(estimate.amount_label ?? "Amount", estimate.label, estimate.amount_help)
        : amountInput(amount.amount_label ?? "Amount", amount.label, amount.amount_help),
    first_amount: () => amountInput(form.first_amount.label, undefined, form.first_amount.help),
    estimate_from: () => (
      <div>
        <Label htmlFor={`${id}-estimate`}>{form.estimate_from.label}</Label>
        <div className="flex flex-wrap items-center gap-2">
          <select
            id={`${id}-estimate`}
            className={cn(selectClass, fields.includes("estimate_count") ? "min-w-48 flex-1 sm:min-w-40" : "w-full min-w-0")}
            value={estimate?.value}
            onChange={(e) => onChange({ estimate_from: e.target.value as EstimateChoice["value"] })}
          >
            {choices.map((c) => (
              <option key={c.value} value={c.value}>
                {c.label}
              </option>
            ))}
          </select>
          {fields.includes("estimate_count") && (
            <span className="flex items-center gap-2 text-sm">
              <Input
                className="w-16"
                type="number"
                min={1}
                max={MAX_COUNT}
                aria-label={`How many ${estimate?.unit ?? "payments"}`}
                value={count}
                onChange={(e) => onChange({ estimate_count: e.target.value })}
              />
              {estimate?.unit}
            </span>
          )}
        </div>
      </div>
    ),
  };

  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
      <div>
        <Label htmlFor={`${id}-from`}>{form.amount_from.label}</Label>
        <select
          id={`${id}-from`}
          className={`${selectClass} w-full`}
          value={amount.value}
          onChange={(e) => choose(e.target.value as AmountChoice["value"])}
        >
          {form.amount_from.choices.map((c) => (
            <option key={c.value} value={c.value}>
              {c.label}
            </option>
          ))}
        </select>
      </div>
      {fields.map((field) => field !== "estimate_count" && <Slot key={field}>{draw[field]()}</Slot>)}
    </div>
  );
}

const Slot = ({ children }: { children: ReactNode }) => <>{children}</>;

/** The next three payments, with where each amount comes from. */
export function NextPayments({
  query,
  current,
  currency,
}: {
  query: ReturnType<typeof useNextPayments>["query"];
  current: boolean;
  currency?: string;
}) {
  const id = useId();
  const { data, error } = query;
  if (error) return <ErrorText>{`Could not work out the next payments: ${error.message}`}</ErrorText>;
  if (!data?.length) return null;
  return (
    <section
      aria-labelledby={id}
      aria-busy={!current}
      className={cn("rounded-lg border border-border bg-muted/30 p-3 text-sm transition-opacity", !current && "opacity-50")}
    >
      <h4 id={id} className="font-semibold">
        {data.length === 1 ? "Next payment" : "Next three payments"}
      </h4>
      <ul className="mt-1 divide-y divide-border">
        {data.map((row) => (
          <li
            key={row.date}
            className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 py-2 sm:grid-cols-[7rem_8rem_minmax(0,1fr)]"
          >
            <span>{formatDate(row.date)}</span>
            <span className="text-right font-medium tabular-nums">
              {row.amount_estimated ? (
                <EstimatedAmount value={row.amount} currency={currency} />
              ) : (
                typographicMinus(formatMoney(row.amount, { currency }))
              )}
            </span>
            <span className="col-span-2 text-muted-foreground sm:col-span-1">{row.amount_source}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
