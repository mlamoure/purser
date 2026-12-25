/** Create / edit form for a scheduled transaction (#236). It is entered as a
 * payee and an optional memo (#534): the schedule's name is derived from them
 * on the server (memo, else payee, else a transfer's other account). The
 * cadence picker writes the RRULE. Three headed groups, everything in sight
 * (#1622): what it is, when it happens, and how Purser matches it to a
 * transaction (`MatchCriteria`). */

import { useId, useRef, useState, type ReactNode } from "react";
import { useMutation } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import type { components } from "../../api/schema";
import CategorySelect from "../../components/CategorySelect";
import { PayeeInput } from "../../components/PayeeInput";
import { toUnits } from "../../components/SplitEditor";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import {
  buildRrule,
  type Cadence,
  cadenceLabel,
  carryRuleExtras,
  pickerParams,
  rruleParams,
  selectClass,
  today,
  WEEKDAY_LABELS,
  WEEKDAYS,
  withUntil,
} from "./cadence";
import { moneyEditText, moneySign } from "../../lib/money";
import { cn } from "../../lib/utils";
import MatchCriteria, { type Criteria, criteriaProblem, criteriaTexts, type PreviewRequest } from "./MatchCriteria";
import ScheduleLines, { type LinesState, linesBody, linesProblem } from "./ScheduleLines";

type ScheduleOut = components["schemas"]["ScheduleOut"];
type ScheduleCreate = components["schemas"]["ScheduleCreate"];
type AccountOut = components["schemas"]["AccountOut"];

/** Fixed or estimated, for the amount option (decision 197): a card payment
 * sized from its statement is estimated. */
function amountKind(f: Pick<FormState, "amount_type" | "payment_amount">): "fixed" | "estimated" {
  if (f.payment_amount && f.payment_amount !== "fixed") return "estimated";
  return f.amount_type;
}

/** Each kind's starting option: the server's DEFAULT_AMOUNT_MATCH. */
function defaultAmountMatch(f: Pick<FormState, "amount_type" | "payment_amount">): FormState["amount_match"] {
  return amountKind(f) === "fixed" ? "exact" : "any";
}

type FormState = Criteria & {
  payee: string;
  memo: string;
  account: string;
  target: string; // category path, or "[account.path]" for a transfer counterparty
  cadence: Cadence;
  weekday: string;
  day: number;
  day2: number;
  month: number;
  custom: string;
  dtstart: string;
  // The end (#1116, decision 211): the last day an occurrence can fall on.
  ends: "never" | "on";
  ends_on: string;
  date_type: "fixed" | "estimated";
  autoEnter: boolean;
  amount_type: "fixed" | "estimated";
  estimate_basis: "last" | "rolling_avg_3" | "rolling_avg_12" | "counterparty_balance";
  amount: string;
  // A payment to a credit card sized from its statement cycle (#674); "" = by the
  // estimate basis, as before.
  payment_amount: "" | "statement_balance" | "minimum_due" | "fixed" | "current_balance";
  later_estimate: "statement_average" | "same_cycle_last_year" | "fixed";
  later_window: number;
};

function initialForm(accounts: AccountOut[], existing?: ScheduleOut, accountPath?: string): FormState {
  const p = existing ? rruleParams(existing.rrule) : {};
  const bymonthday = p.BYMONTHDAY?.split(",").map(Number) ?? [];
  let cadence: Cadence = "monthly";
  if (existing) {
    if (p.FREQ === "WEEKLY") cadence = Number(p.INTERVAL ?? "1") === 2 ? "biweekly" : "weekly";
    else if (p.FREQ === "MONTHLY" && Number(p.INTERVAL ?? "1") === 3) cadence = "quarterly";
    else if (p.FREQ === "MONTHLY" && bymonthday.length === 2) cadence = "semimonthly";
    else if (p.FREQ === "MONTHLY" && Number(p.INTERVAL ?? "1") === 1) cadence = "monthly";
    else if (p.FREQ === "YEARLY") cadence = "yearly";
    else cadence = "custom";
  }
  const counterparty = existing?.counterparty_account_id
    ? accounts.find((a) => a.id === existing.counterparty_account_id)?.path
    : undefined;
  const picker = {
    weekday: p.BYDAY ?? "FR",
    day: bymonthday[0] ?? Number(today().slice(8, 10)),
    day2: bymonthday[1] ?? 20,
    month: Number(p.BYMONTH ?? today().slice(5, 7)),
    custom: existing?.rrule ?? "",
  };
  // The picker shows a rule only when it writes exactly that rule (its end
  // aside); any other shape (every 4 weeks, a monthly rule without a day) is
  // a custom rule, kept as written (#1116).
  if (existing && cadence !== "custom") {
    const built = rruleParams(buildRrule({ ...picker, cadence }));
    const own = pickerParams(existing.rrule);
    const same =
      Object.keys(built).length === Object.keys(own).length &&
      Object.entries(built).every(([k, v]) => own[k] === v);
    if (!same) cadence = "custom";
  }
  if (existing?.once) cadence = "once";
  return {
    payee: existing?.payee ?? "",
    memo: existing?.memo ?? "",
    account: accountPath ?? accounts.find((a) => !a.is_virtual && !a.closed_at)?.path ?? "",
    target: counterparty ? `[${counterparty}]` : (existing?.category_path ?? ""),
    cadence,
    ...picker,
    dtstart: existing?.dtstart ?? today(),
    ends: existing?.ends_on ? "on" : "never",
    ends_on: existing?.ends_on ?? "",
    date_type: existing?.date_type ?? "fixed",
    autoEnter: existing?.autopost_policy !== "wait_for_match",
    amount_type: (existing?.amount_type as "fixed" | "estimated") ?? "fixed",
    estimate_basis: (existing?.estimate_basis as FormState["estimate_basis"]) ?? "rolling_avg_3",
    amount: existing?.amount ? moneyEditText(existing.amount) : "",
    amount_match: existing?.amount_match ?? "exact", // a new schedule starts fixed
    within_amount: existing?.within_amount ? moneyEditText(existing.within_amount) : "",
    within_percent: existing?.within_percent ?? "",
    match_days: existing?.match_days ?? 3,
    payee_match: existing?.payee_match ?? "automatic",
    texts: existing?.payee_match === "contains" ? (existing.payee_match_texts ?? []) : [],
    exact_text: existing?.payee_match === "equals" ? (existing.payee_match_texts?.[0]?.text ?? "") : "",
    payment_amount: existing?.payment_amount ?? "",
    later_estimate: existing?.later_estimate ?? "statement_average",
    later_window: existing?.later_window ?? 6,
  };
}

/** One headed group of the form: its heading and a line under it at the
 * left, its fields at the right (under it on a phone). */
function Group({ heading, about, children }: { heading: string; about: ReactNode; children: ReactNode }) {
  const id = useId();
  return (
    <section
      aria-labelledby={id}
      className="grid gap-x-8 gap-y-4 border-t border-border py-6 first-of-type:border-t-0 first-of-type:pt-2 lg:grid-cols-[13rem_minmax(0,1fr)]"
    >
      <div>
        <h3 id={id} className="font-semibold">
          {heading}
        </h3>
        <p className="mt-1 text-sm text-muted-foreground">{about}</p>
      </div>
      <div className="min-w-0 space-y-4">{children}</div>
    </section>
  );
}

/** Fields side by side, up to three; `wide` stops at two. */
const Fields = ({ wide = false, children }: { wide?: boolean; children: ReactNode }) => (
  <div className={cn("grid grid-cols-1 gap-4 sm:grid-cols-2", !wide && "xl:grid-cols-3")}>{children}</div>
);

const Help = ({ children }: { children: ReactNode }) => (
  <p className="mt-1 text-xs text-muted-foreground">{children}</p>
);

/** A typed figure the server can read, null while it is not one yet ("-"). */
const typedAmount = (value: string) => (toUnits(value) === null ? null : value.trim());

/** A typed tolerance above zero, null while it is not one yet. */
const typedTolerance = (value: string) => ((toUnits(value) ?? 0n) > 0n ? value.trim() : null);

export default function ScheduleForm({
  accounts,
  existing,
  name,
  defaultAccount,
  onDone,
  onCancel,
}: {
  accounts: AccountOut[];
  existing?: ScheduleOut;
  /** New only: the account the form starts on (the forecast's account). */
  defaultAccount?: string;
  /** What `existing` is called where it is listed, never its stored name:
   * that is the memo when the schedule has one (#1609). */
  name?: string | null;
  onDone: () => void;
  onCancel: () => void;
}) {
  const id = useId();
  const [form, setForm] = useState<FormState>(() => {
    const accountPath = existing
      ? accounts.find((a) => a.id === existing.account_id)?.path
      : defaultAccount || undefined;
    return initialForm(accounts, existing, accountPath);
  });
  const [error, setError] = useState<string | null>(null);
  // Split lines (#1079): kept beside the form's fields, sent with them.
  const [lines, setLines] = useState<LinesState>(() => ({
    lines: (existing?.lines ?? []).map((l, index, all) => ({
      category: l.category ?? "",
      amount: moneyEditText(l.amount),
      memo: l.memo ?? "",
      fromLoanTerms: l.from_loan_terms,
      takesDifference: l.takes_difference || (
        existing?.on_difference === "line" &&
        !!existing.difference_target &&
        !l.category?.startsWith("[") &&
        !all.some((item) => item.takes_difference) &&
        index === all.findIndex((item) => item.category === existing.difference_target)
      ),
    })),
    on_difference: existing?.on_difference ?? "line",
    difference_target: existing?.difference_target ?? "",
  }));
  const originalLines = useRef(lines);
  const set = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((f) => {
      const next = { ...f, [key]: value };
      // Switching the amount's kind proposes the new kind's option (decision
      // 197): fixed matches only its amount on its own, estimated any amount.
      if ((key === "amount_type" || key === "payment_amount") && amountKind(next) !== amountKind(f))
        return { ...next, amount_match: defaultAmountMatch(next) };
      // Made one-time, an existing schedule happens on its next due date (or
      // today), never on its original start date (decision 211).
      if (key === "cadence" && value === "once" && f.cadence !== "once" && existing && !existing.once)
        return { ...next, dtstart: existing.next_due ?? today() };
      return next;
    });
  const rrule = buildRrule(form);
  const once = form.cadence === "once";
  const endsOn = !once && form.ends === "on" ? form.ends_on : null;
  // The rule the form opened with, as the picker writes it, and its end: an
  // edit sends a rule only when the person changed the cadence, and an end
  // only when they changed it (#1116).
  const [opened] = useState(() => ({ rrule, endsOn }));
  const isTransfer = form.target.startsWith("[");
  const card = isTransfer
    ? accounts.find((a) => a.path === form.target.slice(1, -1) && a.type === "credit_card")
    : undefined;
  const needsPayee = !isTransfer && form.payee.trim() === "" && form.memo.trim() === "";
  // A transfer's payee is not on the form; one an agent set stays (below).
  const payeeWords = isTransfer ? (existing?.payee ?? "") : form.payee.trim() || form.memo.trim();
  const namesAccount = isTransfer && !payeeWords;
  /** The one thing to say about why it cannot be saved yet. */
  const missing = needsPayee
    ? "Enter a payee (or a memo) to save."
    : !isTransfer && linesProblem(lines) !== null
      ? "Finish the split to save."
      : !rrule
        ? "Enter the repeat rule to save."
        : once && !form.dtstart
          ? "Enter the date to save."
          : form.ends === "on" && !once && form.ends_on === ""
            ? "Enter the last date to save."
            : criteriaProblem(form, namesAccount);

  // What the edit writes for the rule: a custom rule is the whole rule as
  // typed; a picked cadence keeps the end and the extra dates the picker
  // does not edit.
  const editedRule = existing && form.cadence !== "custom" ? carryRuleExtras(rrule, existing.rrule) : rrule;
  // Statement-cycle sizing (#674), only on a payment to a card.
  const cardPayment =
    card && form.payment_amount
      ? {
          payment_amount: form.payment_amount,
          later_estimate: form.later_estimate,
          later_window: form.later_window,
        }
      : null;
  const previewRule = existing && rrule === opened.rrule ? existing.rrule : editedRule;
  const preview: PreviewRequest | null =
    !rrule || !form.account || (once && !form.dtstart)
      ? null
      : {
          account: form.account,
          ...(existing ? { schedule_id: existing.id } : {}),
          ...(once ? { once } : { once, rrule: withUntil(previewRule, endsOn) }),
          dtstart: form.dtstart || null,
          payee: isTransfer ? (existing?.payee ?? null) : form.payee.trim() || null,
          memo: form.memo.trim() || null,
          counterparty_account: isTransfer ? form.target.slice(1, -1) : null,
          amount_type: form.amount_type,
          amount: typedAmount(form.amount),
          estimate_basis: form.amount_type === "estimated" ? form.estimate_basis : null,
          ...cardPayment,
          amount_match: form.amount_match,
          within_amount: form.amount_match === "within" ? typedTolerance(form.within_amount) : null,
          within_percent: form.amount_match === "within" ? typedTolerance(form.within_percent) : null,
          match_days: form.match_days,
          payee_match: form.payee_match,
          payee_match_texts: criteriaTexts(form),
        };

  const save = useMutation({
    mutationFn: async () => {
      const payee = isTransfer ? null : form.payee.trim();
      const memo = form.memo.trim();
      // A one-time schedule is `once: true` (decision 211). On an edit the rule
      // goes only when the cadence changed, the end when it changed, as `ends_on`.
      const cadence: { rrule?: string; once?: boolean; ends_on?: string | null } = once
        ? existing?.once
          ? {}
          : { once: true }
        : !existing
          ? { rrule, ends_on: endsOn }
          : {
              ...(rrule === opened.rrule ? {} : { rrule: editedRule }),
              ...(endsOn === opened.endsOn ? {} : { ends_on: endsOn }),
            };
      const shared = {
        ...cadence,
        dtstart: form.dtstart || null,
        date_type: form.date_type,
        autopost_policy: form.autoEnter ? "auto_post" as const : "wait_for_match" as const,
        amount_type: form.amount_type,
        amount: form.amount === "" ? null : form.amount,
        category: isTransfer || form.target === "" ? null : form.target,
        counterparty_account: isTransfer ? form.target.slice(1, -1) : null,
        estimate_basis: form.amount_type === "estimated" ? form.estimate_basis : null,
        amount_match: form.amount_match,
        within_amount:
          form.amount_match === "within" && form.within_amount.trim() !== ""
            ? form.within_amount.trim()
            : null,
        within_percent:
          form.amount_match === "within" && form.within_percent.trim() !== ""
            ? form.within_percent.trim()
            : null,
        match_days: form.match_days,
        payee_match: form.payee_match,
        payee_match_texts: criteriaTexts(form),
        // An unrelated edit can keep the lines already saved on the schedule.
        ...(isTransfer || (existing && lines === originalLines.current) ? {} : linesBody(lines)),
        // All three null turns an existing schedule's sizing off.
        ...(cardPayment ??
          (card && existing?.payment_amount
            ? { payment_amount: null, later_estimate: null, later_window: null }
            : {})),
      };
      if (existing) {
        // "" clears a payee or memo on the server; a transfer's payee is not ours to touch.
        const { error: err } = await api.PATCH("/schedules/{schedule_id}", {
          params: { path: { schedule_id: existing.id } },
          body: { ...shared, payee, memo },
        });
        if (err) throw new Error(errorDetail(err));
      } else {
        const body: ScheduleCreate = {
          ...shared,
          once,
          account: form.account,
          payee: payee || null,
          memo: memo || null,
          propose: false,
        };
        const { error: err } = await api.POST("/schedules", { body });
        if (err) throw new Error(errorDetail(err));
      }
    },
    onSuccess: onDone,
    onError: (e) => setError(e.message),
  });

  const realAccounts = accounts.filter((a) => !a.is_virtual && !a.closed_at);
  const field = (name: string) => `${id}-${name}`;

  const amountLabel = form.amount_type === "fixed" ? "Amount (negative = money out)" : "Fallback amount";
  const monthDay = ["monthly", "quarterly", "yearly", "semimonthly"].includes(form.cadence);

  return (
    <Card className="mt-4">
      <CardTitle>{existing ? `Edit ${name ?? "scheduled transaction"}` : "New scheduled transaction"}</CardTitle>
      <Group
        heading="What it is"
        about={
          card
            ? "A payment from one of your accounts to a credit card."
            : "The account, what it is called and how much."
        }
      >
        <Fields wide>
          <div>
            <Label htmlFor={field("account")}>Account</Label>
            <select
              id={field("account")}
              className={`${selectClass} w-full`}
              value={form.account}
              disabled={!!existing}
              onChange={(e) => set("account", e.target.value)}
            >
              {realAccounts.map((a) => (
                <option key={a.id} value={a.path}>
                  {a.name}
                </option>
              ))}
            </select>
          </div>
          <div>
            <Label htmlFor={field("target")}>Category, or transfer to</Label>
            <CategorySelect
              id={field("target")}
              className="h-9 text-sm"
              value={form.target}
              currentAccountPath={form.account}
              direction={moneySign(form.amount) > 0 ? "credit" : "debit"}
              onChange={(v) => set("target", v)}
            />
          </div>
          {!isTransfer && (
            <div>
              <Label htmlFor={field("payee")}>Payee</Label>
              <PayeeInput
                id={field("payee")}
                account={form.account}
                value={form.payee}
                onChange={(payee) => set("payee", payee)}
                placeholder="Acme Gym"
                aria-invalid={needsPayee || undefined}
              />
              <Help>What the transaction is called once it is matched.</Help>
            </div>
          )}
          <div className={isTransfer ? "sm:col-span-2" : undefined}>
            <Label htmlFor={field("memo")}>Memo</Label>
            <Input
              id={field("memo")}
              value={form.memo}
              maxLength={200}
              onChange={(e) => set("memo", e.target.value)}
              placeholder="optional note, e.g. family plan"
            />
          </div>
        </Fields>
        {card && (
          <Fields>
            <div>
              <Label htmlFor={field("payment_amount")}>Card payment</Label>
              <select
                id={field("payment_amount")}
                className={`${selectClass} w-full`}
                value={form.payment_amount}
                onChange={(e) => set("payment_amount", e.target.value as FormState["payment_amount"])}
              >
                <option value="">By the amount settings</option>
                <option value="statement_balance">Statement balance</option>
                <option value="minimum_due">Minimum due</option>
                <option value="fixed">Fixed amount</option>
                <option value="current_balance">Current balance</option>
              </select>
              <Help>
                {card.statement_close_day != null
                  ? `Sized from the statement that closes on day ${card.statement_close_day}.`
                  : "Set the card's statement closing day for this to take effect."}
              </Help>
            </div>
            {form.payment_amount !== "" && (
              <div>
                <Label htmlFor={field("later_estimate")}>Later payments</Label>
                <select
                  id={field("later_estimate")}
                  className={`${selectClass} w-full`}
                  value={form.later_estimate}
                  onChange={(e) => set("later_estimate", e.target.value as FormState["later_estimate"])}
                >
                  <option value="statement_average">Average of past statements</option>
                  <option value="same_cycle_last_year">Same statement last year</option>
                  <option value="fixed">Fixed amount</option>
                </select>
              </div>
            )}
            {form.payment_amount !== "" && form.later_estimate !== "fixed" && (
              <div>
                <Label htmlFor={field("later_window")}>Statements to average</Label>
                <Input
                  id={field("later_window")}
                  type="number"
                  min={1}
                  max={24}
                  value={form.later_window}
                  onChange={(e) => set("later_window", Number(e.target.value))}
                />
              </div>
            )}
          </Fields>
        )}
        <Fields wide={form.amount_type === "fixed"}>
          <div>
            <Label htmlFor={field("amount_type")}>Amount</Label>
            <select
              id={field("amount_type")}
              className={`${selectClass} w-full`}
              value={form.amount_type}
              onChange={(e) => set("amount_type", e.target.value as FormState["amount_type"])}
            >
              <option value="fixed">Fixed</option>
              <option value="estimated">Estimated from history</option>
            </select>
          </div>
          {form.amount_type === "estimated" && (
            <div>
              <Label htmlFor={field("estimate_basis")}>Estimate basis</Label>
              <select
                id={field("estimate_basis")}
                className={`${selectClass} w-full`}
                value={form.estimate_basis}
                onChange={(e) => set("estimate_basis", e.target.value as FormState["estimate_basis"])}
              >
                <option value="last">Last matched amount</option>
                <option value="rolling_avg_3">Average of last 3</option>
                <option value="rolling_avg_12">Average of last 12</option>
                {isTransfer && <option value="counterparty_balance">Pay the other account's balance</option>}
              </select>
            </div>
          )}
          <div>
            <Label htmlFor={field("amount")}>{amountLabel}</Label>
            <Input
              id={field("amount")}
              value={form.amount}
              onChange={(e) => set("amount", e.target.value)}
              placeholder="-1500.00"
            />
          </div>
        </Fields>
        {!isTransfer && (
          <ScheduleLines
            state={lines}
            onChange={setLines}
            account={form.account}
            payee={form.payee}
            amount={form.amount}
            amountType={form.amount_type}
          />
        )}
      </Group>

      <Group
        heading="When it happens"
        // Words only (#541): the raw rule is in the custom-rule input.
        about={
          rrule
            ? `${once ? "Happens" : "Repeats"} ${cadenceLabel(endsOn ? withUntil(rrule, endsOn) : rrule, form.dtstart)}`
            : "Repeats by the rule you write."
        }
      >
        <Fields>
          <div>
            <Label htmlFor={field("cadence")}>Repeats</Label>
            <select
              id={field("cadence")}
              className={`${selectClass} w-full`}
              value={form.cadence}
              onChange={(e) => set("cadence", e.target.value as Cadence)}
            >
              <option value="once">Once</option>
              <option value="weekly">Weekly</option>
              <option value="biweekly">Every 2 weeks</option>
              <option value="semimonthly">Twice a month</option>
              <option value="monthly">Monthly</option>
              <option value="quarterly">Every 3 months</option>
              <option value="yearly">Yearly</option>
              <option value="custom">Custom rule</option>
            </select>
          </div>
          {(form.cadence === "weekly" || form.cadence === "biweekly") && (
            <div>
              <Label htmlFor={field("weekday")}>Weekday</Label>
              <select
                id={field("weekday")}
                className={`${selectClass} w-full`}
                value={form.weekday}
                onChange={(e) => set("weekday", e.target.value)}
              >
                {WEEKDAYS.map((d) => (
                  <option key={d} value={d}>
                    {WEEKDAY_LABELS[d]}
                  </option>
                ))}
              </select>
            </div>
          )}
          {monthDay && (
            <div>
              <Label htmlFor={field("day")}>
                {form.cadence === "semimonthly" ? "First day of month" : "Day of month (1–28)"}
              </Label>
              <Input
                id={field("day")}
                type="number"
                min={1}
                max={28}
                value={form.day}
                onChange={(e) => set("day", Number(e.target.value))}
              />
            </div>
          )}
          {form.cadence === "semimonthly" && (
            <div>
              <Label htmlFor={field("day2")}>Second day of month</Label>
              <Input
                id={field("day2")}
                type="number"
                min={1}
                max={28}
                value={form.day2}
                onChange={(e) => set("day2", Number(e.target.value))}
              />
            </div>
          )}
          {form.cadence === "yearly" && (
            <div>
              <Label htmlFor={field("month")}>Month (1–12)</Label>
              <Input
                id={field("month")}
                type="number"
                min={1}
                max={12}
                value={form.month}
                onChange={(e) => set("month", Number(e.target.value))}
              />
            </div>
          )}
          {form.cadence === "custom" && (
            <div className="xl:col-span-2">
              <Label htmlFor={field("custom")}>Rule (RFC 5545 RRULE)</Label>
              <Input
                id={field("custom")}
                value={form.custom}
                onChange={(e) => set("custom", e.target.value)}
                placeholder="FREQ=MONTHLY;BYMONTHDAY=6,20"
              />
            </div>
          )}
          <div>
            <Label htmlFor={field("dtstart")}>{once ? "On" : "Starts from"}</Label>
            <Input
              id={field("dtstart")}
              type="date"
              value={form.dtstart}
              onChange={(e) => set("dtstart", e.target.value)}
            />
            {form.cadence === "biweekly" && (
              <Help>Every 2 weeks counts from here; use the last real occurrence.</Help>
            )}
          </div>
        </Fields>
        <Fields>
          {!once && (
            <div>
              <Label htmlFor={field("ends")}>Ends</Label>
              <select
                id={field("ends")}
                className={`${selectClass} w-full`}
                value={form.ends}
                onChange={(e) => set("ends", e.target.value as FormState["ends"])}
              >
                <option value="never">Never</option>
                <option value="on">On a date</option>
              </select>
            </div>
          )}
          {!once && form.ends === "on" && (
            <div>
              <Label htmlFor={field("ends_on")}>Last date</Label>
              <Input
                id={field("ends_on")}
                type="date"
                value={form.ends_on}
                onChange={(e) => set("ends_on", e.target.value)}
              />
            </div>
          )}
          <div>
            <Label htmlFor={field("date_type")}>Date certainty</Label>
            <select
              id={field("date_type")}
              className={`${selectClass} w-full`}
              value={form.date_type}
              onChange={(e) => set("date_type", e.target.value as FormState["date_type"])}
            >
              <option value="fixed">Known recurring date</option>
              <option value="estimated">Estimated arrival date</option>
            </select>
          </div>
        </Fields>
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            className="size-4"
            checked={form.autoEnter}
            onChange={(e) => set("autoEnter", e.target.checked)}
          />
          Enter automatically on the due date
        </label>
      </Group>

      <Group
        heading="How Purser matches it to a transaction"
        about="A bank transaction is matched to this on its own only when all three agree."
      >
        <MatchCriteria
          value={form}
          onChange={(change) => setForm((f) => ({ ...f, ...change }))}
          request={preview}
          payee={payeeWords}
          transfer={namesAccount}
          estimated={amountKind(form) === "estimated"}
          currency={accounts.find((a) => a.path === form.account)?.currency}
        />
      </Group>

      <div className="border-t border-border pt-4">
        <div className="flex flex-wrap items-center gap-2">
          <Button disabled={save.isPending || missing !== null} onClick={() => save.mutate()}>
            {existing ? "Save" : "Create"}
          </Button>
          <Button variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
          {missing && <p className="text-xs text-muted-foreground">{missing}</p>}
        </div>
        {error && <ErrorText>{error}</ErrorText>}
      </div>
    </Card>
  );
}
