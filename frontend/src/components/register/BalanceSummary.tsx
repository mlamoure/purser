import { usePickable } from "../../agent-ui/Pickable";
import { AgentLiveTag, PreviousValue } from "../../agent-ui/LiveRow";
import { useLiveHighlight } from "../../agent-ui/useLiveHighlight";
import type { MouseEvent, ReactNode } from "react";
import { ArrowRight, Check } from "lucide-react";
import { Link } from "react-router-dom";
import type { components } from "../../api/schema";
import { useClock } from "../../lib/clock";
import { formatDate, formatTimestamp, formatTimestampDay } from "../../lib/dates";
import { absMoney, formatNonzeroMoney as amountText, formatThresholdMoney, moneyEditText, moneySign, sumMoney } from "../../lib/money";
import { cn } from "../../lib/utils";
import { DetailCard } from "../Tooltip";

type BankSnapshot = components["schemas"]["BankSnapshot"];

function line(label: string, value: string, className?: string) {
  return (
    <div className={cn("flex justify-between gap-3", className)}>
      <span className="text-muted-foreground">{label}</span>
      <span className="font-medium tabular-nums">{value}</span>
    </div>
  );
}

const transactions = (count: number) => `${count} transaction${count === 1 ? "" : "s"}`;

const pillClass = "inline-flex items-center gap-2 rounded-full border border-border bg-background px-3 py-1.5 text-center text-xs font-medium";
const figureClass = "text-[1.75rem] font-semibold leading-tight tracking-tight tabular-nums";

export function BalanceSummary({
  snapshot,
  accountId,
  currency,
  card = false,
  creditLimit,
  manualBalance,
  selected,
  href,
  onNavigate,
}: {
  snapshot: BankSnapshot;
  accountId?: string;
  currency: string;
  card?: boolean;
  creditLimit?: string | null;
  manualBalance?: string | null;
  selected: boolean;
  href: string;
  onNavigate: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const clock = useClock();
  const figures = snapshot.comparison ?? snapshot.register_balance;
  const signedBalance = figures?.purser_balance ?? manualBalance;
  const purser = signedBalance == null ? null : amountText(signedBalance, currency);
  const ledgerBalance = usePickable<HTMLSpanElement>(
    accountId && signedBalance != null ? { kind: "account", account_id: accountId, field: "balance" } : undefined,
    `Purser balance · ${signedBalance != null ? amountText(signedBalance, currency) : ""}`,
  );
  const highlight = useLiveHighlight("account", accountId, { purser }, ledgerBalance.element);
  if (signedBalance == null || purser == null) return null;

  const displayAmount = (amount: string) => amountText(amount, currency);
  const remaining = card && creditLimit != null ? sumMoney([creditLimit, signedBalance]) : null;
  const overLimit = remaining != null && moneySign(remaining) < 0;
  const cleared = figures && displayAmount(figures.cleared_balance);
  const uncleared = figures && displayAmount(figures.uncleared_total);
  const pending = figures && displayAmount(figures.pending_at_bank_total);
  const comparison = snapshot.comparison;
  // An investment account: its cash plus its holdings at the fetch's own values (#1456).
  const holdings = comparison?.holdings_value != null && comparison.cash_balance != null
    ? { cash: displayAmount(comparison.cash_balance), value: displayAmount(comparison.holdings_value) }
    : null;
  const stale = snapshot.freshness === "stale";
  const report = comparison && snapshot.balance != null ? displayAmount(snapshot.balance) : null;
  const zone = clock.data?.timezone;
  const reportDate = snapshot.balance_at
    ? formatTimestamp(snapshot.balance_at, zone)
    : snapshot.balance_date
      ? formatDate(snapshot.balance_date)
      : null;
  const day = snapshot.balance_at
    ? formatTimestampDay(snapshot.balance_at, zone)
    : snapshot.balance_date ? formatDate(snapshot.balance_date) : null;
  const age = stale && snapshot.age_days != null
    ? `${snapshot.age_days} day${snapshot.age_days === 1 ? "" : "s"} ago`
    : null;
  const available = snapshot.available_balance == null ? null : card
    ? snapshot.currency != null
      ? amountText(snapshot.available_balance, snapshot.currency)
      : moneyEditText(snapshot.available_balance)
    : displayAmount(snapshot.available_balance);
  const availableLabel = card ? "Available credit (from the bank)" : "Available balance";

  let pill: ReactNode;
  let differenceLabel: ReactNode;
  if (report != null && comparison) {
    const direction = moneySign(comparison.difference);
    const notCleared = moneySign(comparison.not_cleared_total);
    const remainder = moneySign(comparison.unexplained_difference);
    if (stale) {
      pill = <span className={cn(pillClass, "border-dashed text-muted-foreground")}>not compared</span>;
    } else if (direction === 0) {
      if (comparison.not_cleared_count === 0) {
        pill = <span className={cn(pillClass, "border-transparent bg-success-soft text-success")}><Check size={14} aria-hidden /> Same</span>;
      }
    } else {
      if (notCleared !== 0) {
        pill = (
          <Link
            to={href}
            replace
            onClick={onNavigate}
            aria-current={selected ? "true" : undefined}
            className={cn(pillClass, "hover:border-primary hover:bg-primary/10", selected && "border-primary bg-primary/10")}
          >
            {comparison.not_cleared_count} not cleared · {displayAmount(comparison.not_cleared_total)}
            <ArrowRight size={14} aria-hidden className="shrink-0 text-primary" />
          </Link>
        );
      }
      if (remainder !== 0) {
        const offsetting = notCleared === -direction || remainder === -direction;
        const label = `Difference ${amountText(comparison.difference, currency, offsetting ? "always" : "auto")}`;
        if (pill) differenceLabel = <span className="text-xs font-medium text-muted-foreground">{label}</span>;
        else pill = <span className={cn(pillClass, "text-muted-foreground")}>{label}</span>;
      }
    }
  }

  const ledgerFigure = (
    <span {...ledgerBalance.props} {...highlight?.props} className="flex w-fit flex-col gap-0.5 rounded-sm">
      <span className="text-xs text-muted-foreground">
        {holdings ? "Purser balance at the bank's values" : "Purser balance"}
      </span>
      <span className={figureClass}>{purser}</span>
      <PreviousValue previous={highlight?.previous("purser")} current={purser} />
      {highlight?.agent && <AgentLiveTag />}
      <span className="text-xs text-muted-foreground">today</span>
      {holdings && (
        <span className="text-xs text-muted-foreground">
          cash {holdings.cash} + holdings {holdings.value}
        </span>
      )}
      {remaining != null && creditLimit != null && (
        <span className={cn("text-xs", overLimit ? "font-medium text-destructive" : "text-muted-foreground")}>
          {overLimit
            ? `${displayAmount(absMoney(remaining))} over your limit`
            : `Credit remaining ${displayAmount(remaining)} of ${formatThresholdMoney(creditLimit, currency)}`}
        </span>
      )}
      {figures && (
        <span className="sr-only">
          Cleared {cleared}.
          {figures.pending_at_bank_count > 0 && ` Pending at the bank ${pending}.`}
          {" "}Not cleared, {transactions(figures.uncleared_count)}, {uncleared}.
          {" "}Transactions dated after today are not counted.
        </span>
      )}
    </span>
  );

  return (
    <section
      aria-label="Balance summary"
      className={cn(
        "grid items-center gap-4 rounded-lg border border-border bg-card px-5 py-4 sm:gap-5 sm:px-6",
        remaining != null
          ? "sm:grid-cols-[minmax(15rem,1fr)_minmax(12rem,2fr)_1fr]"
          : "sm:grid-cols-[1fr_minmax(12rem,2fr)_1fr]",
      )}
    >
      {figures && cleared != null && uncleared != null && pending != null ? (
        <DetailCard focusable card={
          <div className="space-y-1">
            <p className="mb-2 font-semibold">Purser balance, today</p>
            {line("Cleared", cleared)}
            {figures.pending_at_bank_count > 0 && line("Pending at the bank", pending)}
            {line(`Not cleared · ${figures.uncleared_count}`, uncleared)}
            {line("Purser balance", purser, "border-t border-border pt-1.5")}
            {holdings && (
              <>
                {line("Cash", holdings.cash, "pt-1.5")}
                {line("Holdings at the bank's values", holdings.value)}
              </>
            )}
            <p className="pt-1 text-muted-foreground">Transactions dated after today are not counted.</p>
          </div>
        }>
          {ledgerFigure}
        </DetailCard>
      ) : ledgerFigure}
      <div className={cn("sm:col-start-2", !pill && "hidden sm:block")}>
        {pill && (
          <div className="flex w-full items-center gap-2">
            <span className="h-px flex-1 bg-border" />
            <div className="flex min-w-0 flex-wrap items-center justify-center gap-x-2 gap-y-1">
              {pill}
              {differenceLabel}
            </div>
            <span className="h-px flex-1 bg-border" />
          </div>
        )}
      </div>
      {report == null && !(card && available != null) ? (
        figures && (
          <p className="text-xs text-muted-foreground sm:col-start-3 sm:text-right">
            The bank sent no balance to compare
          </p>
        )
      ) : (
        <DetailCard align="end" focusable card={
          <div className="space-y-1">
            <p className="mb-2 font-semibold">Online balance</p>
            {report != null && line("The bank reported", report)}
            {reportDate && line("As of", reportDate)}
            {available != null && line(availableLabel, available)}
          </div>
        }>
          <span className="flex w-fit flex-col gap-0.5 rounded-sm sm:col-start-3 sm:items-end sm:justify-self-end sm:text-right">
            <span className="text-xs text-muted-foreground">Online balance</span>
            {report == null ? (
              <span className="text-xs text-muted-foreground">The bank sent no balance to compare</span>
            ) : (
              <span className={cn(figureClass, stale && "text-muted-foreground")}>{report}</span>
            )}
            {day && (
              <span className={cn("text-xs", stale ? "font-medium text-warning" : "text-muted-foreground")}>
                as of {day.split(",")[0]}{age && `, ${age}`}
              </span>
            )}
            <span className="sr-only">
              {reportDate && `As of ${reportDate}. `}{available != null && `${availableLabel} ${available}.`}
            </span>
          </span>
        </DetailCard>
      )}
    </section>
  );
}

export function NotClearedTotal({
  snapshot,
  currency,
  filtered,
}: {
  snapshot: BankSnapshot;
  currency: string;
  filtered: boolean;
}) {
  const figures = snapshot.comparison ?? snapshot.register_balance;
  if (!figures || figures.not_cleared_count === 0) return null;
  const total = amountText(figures.not_cleared_total, currency);
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-border px-4 py-2.5 text-sm sm:px-6" aria-label="Not cleared total">
      <span className="font-medium">
        {transactions(figures.not_cleared_count)}{filtered && " on this account"}
      </span>
      <span className="ml-auto font-semibold tabular-nums">{total}</span>
    </div>
  );
}
