/** Cadence helpers for scheduled transactions (#236): the picker's RRULE
 * shapes and the human label the table shows. */

import { formatDate } from "../../lib/dates";

export const selectClass =
  "h-9 rounded-md border border-border bg-card px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

export const WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"] as const;
export const WEEKDAY_LABELS: Record<string, string> = {
  MO: "Monday",
  TU: "Tuesday",
  WE: "Wednesday",
  TH: "Thursday",
  FR: "Friday",
  SA: "Saturday",
  SU: "Sunday",
};

export type Cadence =
  | "once"
  | "weekly"
  | "biweekly"
  | "semimonthly"
  | "monthly"
  | "quarterly"
  | "yearly"
  | "custom";

/** A one-time schedule's rule (decision 211): the server stores it for
 * `once: true`, and any COUNT=1 rule reads as once. */
export const ONCE_RRULE = "FREQ=DAILY;COUNT=1";

/** Cadence picker state → RRULE. The picker covers the shapes detection
 * proposes; anything else is a raw RRULE. */
export function buildRrule(c: {
  cadence: Cadence;
  weekday: string;
  day: number;
  day2: number;
  month: number;
  custom: string;
}): string {
  const day = Math.min(Math.max(c.day, 1), 28);
  const day2 = Math.min(Math.max(c.day2, 1), 28);
  switch (c.cadence) {
    case "once":
      return ONCE_RRULE;
    case "weekly":
      return `FREQ=WEEKLY;BYDAY=${c.weekday}`;
    case "biweekly":
      return `FREQ=WEEKLY;INTERVAL=2;BYDAY=${c.weekday}`;
    case "semimonthly":
      return `FREQ=MONTHLY;BYMONTHDAY=${Math.min(day, day2)},${Math.max(day, day2)}`;
    case "monthly":
      return `FREQ=MONTHLY;BYMONTHDAY=${day}`;
    case "quarterly":
      return `FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=${day}`;
    case "yearly":
      return `FREQ=YEARLY;BYMONTH=${c.month};BYMONTHDAY=${day}`;
    default:
      return c.custom.trim();
  }
}

/** A rule's RRULE line and its other lines (EXDATE, RDATE: agent-authored
 * schedules carry them). Lines split on whitespace, as the server's parser
 * (dateutil) splits them. */
export function ruleLines(rrule: string): { rule: string; extra: string[] } {
  const lines = rrule.trim().split(/\s+/).filter(Boolean);
  const at = lines.findIndex((l) => !/^(EXDATE|RDATE|EXRULE|DTSTART)[;:]/i.test(l));
  if (at < 0) return { rule: "", extra: lines };
  return { rule: lines[at], extra: lines.filter((_, i) => i !== at) };
}

export function rruleParams(rrule: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const part of ruleLines(rrule).rule.replace(/^RRULE:/i, "").split(";")) {
    const [k, v] = part.split("=");
    if (k && v) out[k.toUpperCase()] = v.trim();
  }
  return out;
}

/** The rule's parameters the picker writes: everything but the end
 * (UNTIL, COUNT), which the picker never edits. */
export function pickerParams(rrule: string): Record<string, string> {
  const { UNTIL: _until, COUNT: _count, ...rest } = rruleParams(rrule);
  return rest;
}

/** A cadence the picker built, carrying every part of the previous rule the
 * picker does not edit (#1116): its UNTIL or COUNT and its EXDATE/RDATE lines. */
export function carryRuleExtras(next: string, previous: string): string {
  const old = rruleParams(previous);
  // A one-time rule's COUNT=1 is the "Once" cadence itself, not an end.
  const ends = (["UNTIL", "COUNT"] as const)
    .filter((k) => old[k] && !(k === "COUNT" && old[k] === "1"))
    .map((k) => `${k}=${old[k]}`);
  return [[next, ...ends].join(";"), ...ruleLines(previous).extra].join("\n");
}

const MONTH_NAMES = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];

/** The rule's end as a calendar day (YYYY-MM-DD): its UNTIL's date, read as
 * the server reads `ends_on`; null without one. */
export function ruleUntil(rrule: string): string | null {
  const m = /^(\d{4})(\d{2})(\d{2})/.exec(rruleParams(rrule).UNTIL ?? "");
  return m ? `${m[1]}-${m[2]}-${m[3]}` : null;
}

/** The rule ending on `day` (YYYY-MM-DD), as the server's `ends_on` writes it:
 * UNTIL set or replaced, a COUNT replaced; null removes the UNTIL. */
export function withUntil(rrule: string, day: string | null): string {
  const { rule, extra } = ruleLines(rrule);
  const parts = rule
    .split(";")
    .filter((part) => part && !(day ? ["UNTIL", "COUNT"] : ["UNTIL"]).includes(part.split("=")[0].toUpperCase()));
  if (day) parts.push(`UNTIL=${day.replaceAll("-", "")}`);
  return [parts.join(";"), ...extra].join("\n");
}

/** Human cadence for the table, mirroring core_forecasting.cadence_label
 * plus the day-of-month detail the RRULE carries, the end ("until Dec 31,
 * 2026") and a one-time schedule's day ("once on Jan 2, 2027", from dtstart). */
export function cadenceLabel(rrule: string, dtstart?: string | null): string {
  const p = rruleParams(rrule);
  if (p.COUNT === "1") return dtstart ? `once on ${formatDate(dtstart)}` : "once";
  const until = ruleUntil(rrule);
  const label = repeatLabel(rrule, p);
  return until ? `${label}, until ${formatDate(until)}` : label;
}

function repeatLabel(rrule: string, p: Record<string, string>): string {
  const interval = Number(p.INTERVAL ?? "1");
  // -1 is the month's last day (#1189: detection drafts it for a month-end bill).
  const days = p.BYMONTHDAY
    ? ` on the ${p.BYMONTHDAY.split(",").map((d) => (d === "-1" ? "last day" : d)).join(" & ")}`
    : "";
  const weekday = p.BYDAY ? ` on ${WEEKDAY_LABELS[p.BYDAY] ?? p.BYDAY}` : "";
  switch (p.FREQ) {
    case "WEEKLY":
      return (interval === 1 ? "weekly" : interval === 2 ? "every 2 weeks" : `every ${interval} weeks`) + weekday;
    case "MONTHLY":
      if (interval === 1) return (p.BYMONTHDAY?.includes(",") ? "semi-monthly" : "monthly") + days;
      return `every ${interval} months${days}`;
    case "YEARLY":
      return `yearly${p.BYMONTH ? ` in ${MONTH_NAMES[Number(p.BYMONTH) - 1] ?? `month ${p.BYMONTH}`}` : ""}${days}${/EXDATE/i.test(rrule) ? " (with exclusions)" : ""}`;
    case "DAILY":
      return interval === 1 ? "daily" : `every ${interval} days`;
    default:
      // Never the raw RRULE (#541): it stays in the form's advanced input.
      return "custom schedule";
  }
}

export function today(): string {
  return new Date().toISOString().slice(0, 10);
}
