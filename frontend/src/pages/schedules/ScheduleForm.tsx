/** Create / edit form for a scheduled transaction (#236). It is entered as a
 * payee and an optional memo (#534): the schedule's name is derived from them
 * on the server (memo, else payee, else a transfer's other account). The
 * cadence picker writes the RRULE. Under Advanced, a rule for the bank's
 * payee text (#1186, decision 224), with a preview of the account's recent
 * bank descriptions and which of them the rule takes. */

import { useId, useRef, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { useDebouncedValue } from "../../lib/useDebouncedValue";
import type { components } from "../../api/schema";
import CategorySelect from "../../components/CategorySelect";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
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
import { ChevronRight } from "lucide-react";
import { AMOUNT_MATCH_LABELS } from "../../lib/labels";
import { cn } from "../../lib/utils";
import { moneyEditText, moneySign } from "../../lib/money";
import ScheduleLines, { type LinesState, linesBody, linesProblem } from "./ScheduleLines";

type ScheduleOut = components["schemas"]["ScheduleOut"];
type ScheduleCreate = components["schemas"]["ScheduleCreate"];
type AccountOut = components["schemas"]["AccountOut"];
type PayeeMatch = ScheduleOut["payee_match"];

const PAYEE_MATCH_LABELS: Record<PayeeMatch, string> = {
  automatic: "Automatic",
  equals: "Bank payee equals",
  contains: "Bank payee contains",
};
// The preview asks once typing pauses this long.
const PREVIEW_DEBOUNCE_MS = 300;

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

type FormState = {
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
  // How far the amount may differ for a match to be certain (decision 197):
  // exact, within an amount or a percent, or any; the dates within match_days.
  // A fixed amount starts at exact, an estimated one at any.
  amount_match: "exact" | "within" | "any";
  within_amount: string;
  within_percent: string;
  match_days: number;
  // The bank's payee text (decision 224): automatic is the payee similarity;
  // equals and contains name the text a bank row must carry to match.
  payee_match: PayeeMatch;
  payee_match_text: string;
  // A payment to a credit card sized from its statement cycle (#674); "" = by the
  // estimate basis, as before.
  payment_amount: "" | "statement_balance" | "cycle_to_date" | "minimum_due" | "fixed" | "current_balance";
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
    amount: existing?.amount ?? "",
    amount_match: existing?.amount_match ?? "exact", // a new schedule starts fixed
    within_amount: existing?.within_amount ? moneyEditText(existing.within_amount) : "",
    within_percent: existing?.within_percent ?? "",
    match_days: existing?.match_days ?? 3,
    payee_match: existing?.payee_match ?? "automatic",
    payee_match_text: existing?.payee_match_text ?? "",
    payment_amount: existing?.payment_amount ?? "",
    later_estimate: existing?.later_estimate ?? "statement_average",
    later_window: existing?.later_window ?? 6,
  };
}

/** The account's recent bank descriptions (GET /schedules/payee-match-preview),
 * newest first, with the ones the rule takes marked. With Automatic or no
 * text the server gives no verdict and the list is just the descriptions. */
function PayeeMatchPreview({ account, mode, text }: { account: string; mode: PayeeMatch; text: string }) {
  const typed = useDebouncedValue(text.trim(), PREVIEW_DEBOUNCE_MS);
  const ruleText = mode === "automatic" ? "" : typed;
  const preview = useQuery({
    queryKey: ["schedules", "payee-match-preview", account, mode, ruleText],
    queryFn: async () => {
      const { data, error } = await api.GET("/schedules/payee-match-preview", {
        params: { query: { account, mode, ...(ruleText ? { text: ruleText } : {}) } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
    enabled: !!account,
    // The last answer stays while the next one loads, so the list does not blink.
    placeholderData: (previous) => previous,
  });
  const rows = preview.data?.rows ?? [];
  const verdict = rows.some((r) => r.matches !== null);
  return (
    <section aria-label="Recent bank text on this account" className="rounded-md border border-border p-2 text-xs">
      <p className="font-medium text-muted-foreground">Recent bank text on this account</p>
      {preview.error && <ErrorText>{`Could not load the bank text: ${preview.error.message}`}</ErrorText>}
      {preview.isPending && (
        <p role="status" className="mt-1 text-muted-foreground">
          Loading the bank text…
        </p>
      )}
      {preview.data && rows.length === 0 && (
        <p className="mt-1 text-muted-foreground">No recent bank rows on this account.</p>
      )}
      {preview.data && verdict && (
        <p role="status" className="mt-1">
          The rule takes {preview.data.matched} of the {preview.data.scanned} recent bank{" "}
          {preview.data.scanned === 1 ? "row" : "rows"}.
        </p>
      )}
      {rows.length > 0 && (
        <ul className="mt-1 max-h-56 space-y-0.5 overflow-y-auto">
          {rows.map((r) => {
            const name = r.payee || r.description || "no description";
            return (
              <li
                key={`${r.payee ?? ""}|${r.description ?? ""}`}
                className={cn("flex flex-wrap items-center gap-x-2", r.matches === false && "text-muted-foreground")}
              >
                <span className="break-words font-medium">{name}</span>
                {r.payee && r.description && r.description !== r.payee && (
                  <span className="break-words">{r.description}</span>
                )}
                <span className="text-muted-foreground">
                  last {formatDate(r.last_date)} · {r.count === 1 ? "1 row" : `${r.count} rows`}
                </span>
                {r.matches === true && <Badge>matches</Badge>}
                {r.matches === false && <span className="sr-only">does not match</span>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

export default function ScheduleForm({
  accounts,
  existing,
  defaultAccount,
  bankPayeeText,
  onDone,
  onCancel,
}: {
  accounts: AccountOut[];
  existing?: ScheduleOut;
  /** New only: the account the form starts on (the forecast's account). */
  defaultAccount?: string;
  /** A bank text to remember (a payee card's "Remember this bank text",
   * decision 397): the form opens at Bank payee contains with it, under
   * Advanced, where the preview shows what it takes. Nothing is saved
   * until the person saves. */
  bankPayeeText?: string;
  onDone: () => void;
  onCancel: () => void;
}) {
  const id = useId();
  const [form, setForm] = useState<FormState>(() => {
    const accountPath = existing
      ? accounts.find((a) => a.id === existing.account_id)?.path
      : defaultAccount || undefined;
    const initial = initialForm(accounts, existing, accountPath);
    return bankPayeeText
      ? { ...initial, payee_match: "contains", payee_match_text: bankPayeeText }
      : initial;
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
      // 197): fixed settles only its amount on its own, estimated any amount.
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
  const needsEnd = form.ends === "on" && !once && form.ends_on === "";
  const needsTolerance =
    form.amount_match === "within" &&
    form.within_amount.trim() === "" &&
    form.within_percent.trim() === "";
  // Advanced: closed unless the schedule already has a payee rule.
  const [advanced, setAdvanced] = useState(form.payee_match !== "automatic");
  const payeeRule = form.payee_match !== "automatic";
  const needsPayeeText = payeeRule && form.payee_match_text.trim() === "";

  const save = useMutation({
    mutationFn: async () => {
      const payee = isTransfer ? null : form.payee.trim();
      const memo = form.memo.trim();
      // A one-time schedule is `once: true` (decision 211). On an edit the rule
      // goes only when the cadence changed: a custom rule is the whole rule as
      // typed; a picked cadence keeps the end and the extra dates the picker
      // does not edit. The end goes when it changed, as `ends_on`.
      const cadence: { rrule?: string; once?: boolean; ends_on?: string | null } = once
        ? existing?.once
          ? {}
          : { once: true }
        : !existing
          ? { rrule, ends_on: endsOn }
          : {
              ...(rrule === opened.rrule
                ? {}
                : { rrule: form.cadence === "custom" ? rrule : carryRuleExtras(rrule, existing.rrule) }),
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
        payee_match_text: payeeRule ? form.payee_match_text.trim() : null,
        // An unrelated edit can keep the lines already saved on the schedule.
        ...(isTransfer || (existing && lines === originalLines.current) ? {} : linesBody(lines)),
        // Statement-cycle sizing (#674) only on a payment to a card; all three null
        // turns it off on an edit.
        ...(card
          ? form.payment_amount
            ? {
                payment_amount: form.payment_amount,
                later_estimate: form.later_estimate,
                later_window: form.later_window,
              }
            : existing?.payment_amount
              ? { payment_amount: null, later_estimate: null, later_window: null }
              : {}
          : {}),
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

  return (
    <Card className="mt-4">
      <CardTitle>{existing ? `Edit ${existing.name}` : "New scheduled transaction"}</CardTitle>
      <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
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
            value={form.target}
            currentAccountPath={form.account}
            direction={moneySign(form.amount) > 0 ? "credit" : "debit"}
            onChange={(v) => set("target", v)}
          />
          <p className="mt-1 text-xs text-muted-foreground">
            A transfer target makes this a two-account schedule (card payment, contribution).
          </p>
        </div>
        {!isTransfer ? (
          <div>
            <Label htmlFor={field("payee")}>Payee</Label>
            <Input
              id={field("payee")}
              value={form.payee}
              onChange={(e) => set("payee", e.target.value)}
              placeholder="Acme Gym"
              aria-invalid={needsPayee || undefined}
            />
          </div>
        ) : (
          <div />
        )}
        <div className="md:col-span-2">
          <Label htmlFor={field("memo")}>Memo</Label>
          <Input
            id={field("memo")}
            value={form.memo}
            maxLength={200}
            onChange={(e) => set("memo", e.target.value)}
            placeholder="optional note, e.g. family plan"
          />
        </div>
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
        <div />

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
            <option value="custom">Custom rule (advanced)</option>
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
        {(form.cadence === "monthly" ||
          form.cadence === "quarterly" ||
          form.cadence === "yearly" ||
          form.cadence === "semimonthly") && (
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
          <div className="md:col-span-2">
            <Label htmlFor={field("custom")}>Rule (RFC 5545 RRULE)</Label>
            <Input
              id={field("custom")}
              value={form.custom}
              onChange={(e) => set("custom", e.target.value)}
              placeholder="FREQ=MONTHLY;BYMONTHDAY=6,20"
            />
          </div>
        )}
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
            {form.ends === "on" && (
              <>
                <Label htmlFor={field("ends_on")}>Last date</Label>
                <Input
                  id={field("ends_on")}
                  type="date"
                  value={form.ends_on}
                  onChange={(e) => set("ends_on", e.target.value)}
                />
                <p className="mt-1 text-xs text-muted-foreground">
                  An occurrence on this day still happens; none after it.
                </p>
              </>
            )}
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
          <Label htmlFor={field("dtstart")}>{once ? "On" : "Starts from"}</Label>
          <Input
            id={field("dtstart")}
            type="date"
            value={form.dtstart}
            onChange={(e) => set("dtstart", e.target.value)}
          />
          {!once && (
            <p className="mt-1 text-xs text-muted-foreground">
              Every-2-weeks counts from here; use the last real occurrence.
            </p>
          )}
        </div>

        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            className="size-4"
            checked={form.autoEnter}
            onChange={(e) => set("autoEnter", e.target.checked)}
          />
          Enter automatically on the due date
        </label>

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
        {card && (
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
              <option value="cycle_to_date">Cycle spending to date (no projection)</option>
              <option value="minimum_due">Minimum due</option>
              <option value="fixed">Fixed amount</option>
              <option value="current_balance">Current balance</option>
            </select>
            <p className="mt-1 text-xs text-muted-foreground">
              {card.statement_close_day != null
                ? `Sized from the statement that closes on day ${card.statement_close_day}.`
                : "Set the card's statement closing day for this to take effect."}
            </p>
          </div>
        )}
        {card && form.payment_amount !== "" && (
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
            {form.later_estimate !== "fixed" && (
              <>
                <Label htmlFor={field("later_window")}>Statements to average</Label>
                <Input
                  id={field("later_window")}
                  type="number"
                  min={1}
                  max={24}
                  value={form.later_window}
                  onChange={(e) => set("later_window", Number(e.target.value))}
                />
              </>
            )}
          </div>
        )}
        <div>
          <Label htmlFor={field("amount")}>
            {form.amount_type === "fixed" ? "Amount (negative = money out)" : "Fallback amount"}
          </Label>
          <Input
            id={field("amount")}
            value={form.amount}
            onChange={(e) => set("amount", e.target.value)}
            placeholder="-1500.00"
          />
        </div>
        <div className="md:col-span-3">
          <Label htmlFor={field("amount_match")}>Amount may differ</Label>
          <div className="flex flex-wrap items-end gap-3">
            <select
              id={field("amount_match")}
              className={selectClass}
              value={form.amount_match}
              onChange={(e) => set("amount_match", e.target.value as FormState["amount_match"])}
            >
              {Object.entries(AMOUNT_MATCH_LABELS).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
            {form.amount_match === "within" && (
              <>
                <div>
                  <Label htmlFor={field("within_amount")}>Within amount</Label>
                  <Input
                    id={field("within_amount")}
                    className="w-28"
                    inputMode="decimal"
                    value={form.within_amount}
                    onChange={(e) => set("within_amount", e.target.value)}
                    placeholder="5.00"
                  />
                </div>
                <div>
                  <Label htmlFor={field("within_percent")}>or percent</Label>
                  <Input
                    id={field("within_percent")}
                    className="w-20"
                    inputMode="decimal"
                    value={form.within_percent}
                    onChange={(e) => set("within_percent", e.target.value)}
                    placeholder="2"
                  />
                </div>
              </>
            )}
            <div>
              <Label htmlFor={field("match_days")}>Dates within (days)</Label>
              <Input
                id={field("match_days")}
                className="w-20"
                type="number"
                min={0}
                max={5}
                value={form.match_days}
                onChange={(e) => set("match_days", Number(e.target.value))}
              />
            </div>
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            A bank row from the payee, this close in date and amount, with no other transaction as
            likely, is a certain match; a different amount the option does not allow waits as a
            card saying the amount changed. Whether a certain match is confirmed on its own or
            waits for you is set in Settings. With &quot;Any amount&quot;, a different charge from
            the same payee that arrives inside the date window before the real one can settle the
            bill: for a payee that also sends other amounts (an employer that pays a bonus, a shop
            you also buy from), choose &quot;Within an amount or percent&quot;.
          </p>
        </div>
        <div className="md:col-span-3">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            aria-expanded={advanced}
            aria-controls={field("advanced")}
            onClick={() => setAdvanced((open) => !open)}
          >
            <ChevronRight aria-hidden="true" className={cn("h-4 w-4 transition-transform", advanced && "rotate-90")} />
            Advanced
          </Button>
          {advanced && (
            <div id={field("advanced")} className="mt-2 space-y-2">
              <div className="flex flex-wrap items-end gap-3">
                <div>
                  <Label htmlFor={field("payee_match")} className="block">
                    Match the bank&apos;s payee
                  </Label>
                  <select
                    id={field("payee_match")}
                    className={selectClass}
                    value={form.payee_match}
                    onChange={(e) => set("payee_match", e.target.value as PayeeMatch)}
                  >
                    {Object.entries(PAYEE_MATCH_LABELS).map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                  </select>
                </div>
                {payeeRule && (
                  <div className="min-w-48 flex-1 sm:max-w-80">
                    <Label htmlFor={field("payee_match_text")}>Bank payee text (required)</Label>
                    <Input
                      id={field("payee_match_text")}
                      required
                      maxLength={200}
                      aria-invalid={needsPayeeText || undefined}
                      value={form.payee_match_text}
                      onChange={(e) => set("payee_match_text", e.target.value)}
                      placeholder="EXAMPLE GYM"
                    />
                  </div>
                )}
              </div>
              <p className="text-xs text-muted-foreground">
                Automatic compares the bank row&apos;s payee with the schedule&apos;s. When a rule is set, only
                bank rows whose payee or bank text pass it can match this schedule; case, accents and
                punctuation are ignored. &quot;Contains&quot; looks for the text as whole words.
              </p>
              <PayeeMatchPreview
                account={accounts.find((a) => a.path === form.account)?.id ?? form.account}
                mode={form.payee_match}
                text={form.payee_match_text}
              />
            </div>
          )}
        </div>
      </div>
      <p className="mt-3 text-xs text-muted-foreground">
        {/* Words only (#541): the raw rule is in the custom-rule input above. */}
        {once ? "Happens" : "Repeats"}{" "}
        {rrule ? cadenceLabel(endsOn ? withUntil(rrule, endsOn) : rrule, form.dtstart) : "—"}
      </p>
      {needsPayee && <p className="mt-1 text-xs text-muted-foreground">Enter a payee (or a memo) to save.</p>}
      {needsTolerance && (
        <p className="mt-1 text-xs text-muted-foreground">Enter an amount or a percent to save.</p>
      )}
      {needsPayeeText && (
        <p className="mt-1 text-xs text-muted-foreground">
          Enter the bank payee text to save, or set the bank&apos;s payee back to Automatic.
        </p>
      )}
      {error && <ErrorText>{error}</ErrorText>}
      <div className="mt-3 flex gap-2">
        <Button
          disabled={
            save.isPending ||
            needsPayee ||
            needsTolerance ||
            needsPayeeText ||
            needsEnd ||
            !rrule ||
            (once && !form.dtstart) ||
            (!isTransfer && linesProblem(lines) !== null)
          }
          onClick={() => save.mutate()}
        >
          {existing ? "Save" : "Create"}
        </Button>
        <Button variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </Card>
  );
}
