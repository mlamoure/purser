import type { ReactNode } from "react";
import { formatDate } from "../lib/dates";

export function comparisonDate(day: string) {
  return formatDate(day).replace(/, \d{4}$/, "");
}

type EvidenceRow = {
  source: string;
  date: string;
  description: ReactNode;
  amount: ReactNode;
};

export default function MatchEvidence({ rows }: { rows: EvidenceRow[] }) {
  const oneYear = rows.every((row) => row.date.slice(0, 4) === rows[0]?.date.slice(0, 4));
  return (
    <ul className="mt-3 divide-y divide-border rounded-md border border-border bg-muted/30 text-xs">
      {rows.map(({ source, date, description, amount }, i) => (
        <li
          key={i}
          className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-3 gap-y-1 px-3 py-2 sm:grid-cols-[4.5rem_6rem_minmax(0,1fr)_auto]"
        >
          <span className="font-medium text-muted-foreground">{source}</span>
          <time className="whitespace-nowrap text-right text-muted-foreground sm:text-left" dateTime={date}>
            {oneYear ? comparisonDate(date) : formatDate(date)}
          </time>
          <span className="min-w-0 break-words">{description}</span>
          <span className="whitespace-nowrap text-right font-semibold tabular-nums">{amount}</span>
        </li>
      ))}
    </ul>
  );
}
