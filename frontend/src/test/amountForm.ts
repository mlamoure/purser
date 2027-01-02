/* What `GET /schedules/amount-form` answers (#1900), for the schedule form's
 * tests: a bill's choices, and a credit card payment's. */

import type { components } from "../api/schema";

type AmountForm = components["schemas"]["AmountForm"];
type Choice = components["schemas"]["AmountChoiceOut"];
type Estimate = components["schemas"]["EstimateChoiceOut"];

const estimates = (past: "payment" | "statement", count: number, first: boolean): Estimate[] => {
  const typedHere: Estimate["fields"] = first ? ["first_amount"] : [];
  return [
    { value: "last", label: `The last ${past}`, fields: typedHere },
    {
      value: "average",
      label: "Average of the last",
      unit: `${past}s`,
      count_default: count,
      fields: ["estimate_count", ...typedHere],
    },
    { value: "last_year", label: "Same time last year", fields: typedHere },
  ];
};

type Over = { values?: Partial<AmountForm["values"]>; history?: boolean };

export function billForm({ values, history = false }: Over = {}): AmountForm {
  const sign = { amount_help: "Negative = money out", amount_sign: "signed" as const };
  const choices: Choice[] = [
    {
      value: "fixed",
      label: "Fixed amount",
      amount_match: "exact",
      fields: ["amount"],
      amount_label: "Amount",
      amount_required: true,
      ...sign,
      estimate_choices: [],
    },
    {
      value: "estimate",
      label: "Estimate",
      amount_match: "any",
      fields: ["estimate_from"],
      estimate_choices: [
        ...estimates("payment", 3, !history),
        { value: "typed", label: "An amount I type", fields: ["amount"], amount_label: "Amount", ...sign },
      ],
    },
  ];
  return {
    kind: "bill",
    values: {
      amount_from: "fixed",
      estimate_from: null,
      estimate_count: null,
      amount: null,
      statement_close_day: null,
      ...values,
    },
    amount_from: { label: "Amount", choices },
    estimate_from: { label: "Estimate from" },
    first_amount: { label: "Amount until there are past payments", help: sign.amount_help, sign: "signed" },
    statement_close_day: null,
  };
}

export function cardForm({
  values,
  history = false,
  payments = history,
  suggested = null,
}: Over & { /** Past payments of this schedule, read while no closing day is known. */ payments?: boolean;
  suggested?: number | null } = {}): AmountForm {
  const all = (past: "payment" | "statement"): Estimate[] => [
    ...estimates(past, 6, past === "statement" ? !history : !payments),
    {
      value: "typed",
      label: "An amount I type",
      fields: ["amount"],
      amount_label: "Amount",
      amount_help: null,
      amount_sign: "positive",
    },
    { value: "none", label: "No estimate", fields: [] },
  ];
  const choices: Choice[] = [
    {
      value: "statement_balance",
      label: "Statement balance",
      amount_match: "any",
      fields: ["statement_close_day", "estimate_from"],
      estimate_choices: all("statement"),
      estimate_choices_without_close_day: all("payment"),
    },
    {
      value: "current_balance",
      label: "Current balance",
      amount_match: "any",
      fields: ["estimate_from"],
      estimate_choices: all("statement"),
      estimate_choices_without_close_day: all("payment"),
    },
    {
      value: "minimum_due",
      label: "Minimum due",
      amount_match: "any",
      fields: ["statement_close_day", "amount", "estimate_from"],
      amount_label: "Minimum due",
      amount_required: false,
      amount_help: "Leave it empty and Purser estimates 40.00, or 1% of the statement when that is more.",
      amount_sign: "positive",
      estimate_from_when_amount_empty: true,
      estimate_choices: estimates("statement", 6, false),
      estimate_choices_without_close_day: estimates("payment", 6, false),
    },
    {
      value: "fixed",
      label: "Fixed amount",
      amount_match: "exact",
      fields: ["amount"],
      amount_label: "Amount",
      amount_required: true,
      amount_help: null,
      amount_sign: "positive",
      estimate_choices: [],
    },
  ];
  return {
    kind: "card_payment",
    values: {
      amount_from: "statement_balance",
      estimate_from: "average",
      estimate_count: 6,
      amount: null,
      statement_close_day: null,
      ...values,
    },
    amount_from: { label: "Amount", choices },
    estimate_from: { label: "Estimate from" },
    first_amount: { label: "Amount until there are past payments", help: null, sign: "positive" },
    statement_close_day: {
      label: "Statement closes on day",
      suggested,
      suggestion: suggested === null ? null : `Day ${suggested}: 9 of 12 payments`,
      without: "Without it, every payment takes Estimate from.",
    },
  };
}
