/* The Spending page's periods (#828): which days a choice in the period
 * picker covers, the period before it of the same length, and the months the
 * chart shows. Days stay "YYYY-MM-DD" strings; arithmetic is UTC calendar
 * arithmetic on their digits, so no time zone can move a day. */

export type PeriodKey =
  | "this-month"
  | "last-month"
  | "this-quarter"
  | "this-year"
  | "last-12-months"
  | "custom";

export const PERIOD_OPTIONS: readonly { value: PeriodKey; label: string }[] = [
  { value: "this-month", label: "This month" },
  { value: "last-month", label: "Last month" },
  { value: "this-quarter", label: "This quarter" },
  { value: "this-year", label: "This year" },
  { value: "last-12-months", label: "Last 12 months" },
  { value: "custom", label: "Custom dates" },
];

/** First and last day counted, both inclusive. */
export type DayRange = { start: string; end: string };

export type Period = DayRange & {
  key: PeriodKey;
  /** A past occurrence of a preset, anchored to its first day. */
  anchored?: true;
  /** The period before, of the same length, for the "than October" changes. */
  previous: DayRange;
};

const LONG_MONTHS = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

const DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

type Ymd = { y: number; m: number; d: number }; // m is 1-12

function parseDay(day: string | null | undefined): Ymd | null {
  const match = day ? DAY.exec(day) : null;
  if (!match) return null;
  const ymd = { y: Number(match[1]), m: Number(match[2]), d: Number(match[3]) };
  if (ymd.m < 1 || ymd.m > 12 || ymd.d < 1 || ymd.d > daysInMonth(ymd.y, ymd.m)) return null;
  return ymd;
}

const pad = (n: number, width = 2) => String(n).padStart(width, "0");
const formatDay = ({ y, m, d }: Ymd) => `${pad(y, 4)}-${pad(m)}-${pad(d)}`;

function daysInMonth(y: number, m: number): number {
  return new Date(Date.UTC(y, m, 0)).getUTCDate();
}

/** The month `months` after (before, when negative) y-m. */
function addMonths(y: number, m: number, months: number): { y: number; m: number } {
  const index = y * 12 + (m - 1) + months;
  return { y: Math.floor(index / 12), m: (index % 12) + 1 };
}

const dayNumber = ({ y, m, d }: Ymd) => Date.UTC(y, m - 1, d) / 86_400_000;

function fromDayNumber(n: number): Ymd {
  const date = new Date(n * 86_400_000);
  return { y: date.getUTCFullYear(), m: date.getUTCMonth() + 1, d: date.getUTCDate() };
}

const isMonthEnd = ({ y, m, d }: Ymd) => d === daysInMonth(y, m);

/** A day moved by whole months, its day clamped to the month's length; a
 * month's last day stays the last day ("Nov 30" back one month is "Oct 31"). */
function shiftDay(day: Ymd, months: number, keepMonthEnd: boolean): Ymd {
  const { y, m } = addMonths(day.y, day.m, months);
  const last = daysInMonth(y, m);
  return { y, m, d: keepMonthEnd && isMonthEnd(day) ? last : Math.min(day.d, last) };
}

function shiftRange(range: { start: Ymd; end: Ymd }, months: number): DayRange {
  return {
    start: formatDay(shiftDay(range.start, months, false)),
    end: formatDay(shiftDay(range.end, months, true)),
  };
}

function wholeMonthCount(start: Ymd, end: Ymd): number | null {
  return start.d === 1 && isMonthEnd(end) ? (end.y - start.y) * 12 + end.m - start.m + 1 : null;
}

function adjacentDays(start: Ymd, end: Ymd, direction: -1 | 1): DayRange {
  const length = dayNumber(end) - dayNumber(start) + 1;
  return {
    start: formatDay(fromDayNumber(dayNumber(start) + length * direction)),
    end: formatDay(fromDayNumber(dayNumber(end) + length * direction)),
  };
}

/** The first and last day of the month "YYYY-MM". */
export function monthRange(month: string): DayRange {
  const y = Number(month.slice(0, 4));
  const m = Number(month.slice(5, 7));
  return { start: `${month}-01`, end: `${month}-${pad(daysInMonth(y, m))}` };
}

/** The month "YYYY-MM" a day falls in. */
export const monthOf = (day: string) => day.slice(0, 7);

/** The month before (or after, with a positive `months`) "YYYY-MM". */
export function addToMonth(month: string, months: number): string {
  const { y, m } = addMonths(Number(month.slice(0, 4)), Number(month.slice(5, 7)), months);
  return `${pad(y, 4)}-${pad(m)}`;
}

/** The custom range in the address, or null when it is missing, malformed
 * or backwards. */
export function customRange(start: string | null, end: string | null): DayRange | null {
  const s = parseDay(start);
  const e = parseDay(end);
  if (!s || !e || dayNumber(s) > dayNumber(e)) return null;
  return { start: formatDay(s), end: formatDay(e) };
}

/** The period the address names, on the ledger day `today`. An unknown
 * period, or a custom one without a valid range, is this month. */
export function resolvePeriod(params: URLSearchParams, today: string): Period {
  const now = parseDay(today) ?? { y: 1970, m: 1, d: 1 };
  const key = (params.get("period") ?? "this-month") as PeriodKey;
  const monthStart = (y: number, m: number): Ymd => ({ y, m, d: 1 });
  const build = (k: PeriodKey, start: Ymd, end: Ymd, months: number | null): Period => ({
    key: k,
    start: formatDay(start),
    end: formatDay(end),
    previous: months === null ? adjacentDays(start, end, -1) : shiftRange({ start, end }, -months),
  });
  const preset = (k: PeriodKey, start: Ymd, end: Ymd, months: number): Period => {
    const anchor = parseDay(params.get("period_start"));
    if (anchor?.d === 1 && formatDay(anchor) < formatDay(start)) {
      const last = addMonths(anchor.y, anchor.m, months - 1);
      return { ...build(k, anchor, { ...last, d: daysInMonth(last.y, last.m) }, months), anchored: true };
    }
    return build(k, start, end, months);
  };
  switch (key) {
    case "last-month": {
      const { y, m } = addMonths(now.y, now.m, -1);
      return preset(key, monthStart(y, m), { y, m, d: daysInMonth(y, m) }, 1);
    }
    case "this-quarter": {
      const first = now.m - ((now.m - 1) % 3);
      return preset(key, monthStart(now.y, first), now, 3);
    }
    case "this-year":
      return preset(key, monthStart(now.y, 1), now, 12);
    case "last-12-months": {
      const { y, m } = addMonths(now.y, now.m, -11);
      return preset(key, monthStart(y, m), now, 12);
    }
    case "custom": {
      const range = customRange(params.get("start"), params.get("end"));
      if (range) {
        const start = parseDay(range.start)!;
        const end = parseDay(range.end)!;
        // Whole calendar months compare with the same number of months
        // before (a chosen bar: October against September); any other
        // range with the same number of days just before it.
        return build(key, start, end, wholeMonthCount(start, end));
      }
      break;
    }
  }
  return key === "this-month"
    ? preset("this-month", monthStart(now.y, now.m), now, 1)
    : build("this-month", monthStart(now.y, now.m), now, 1);
}

/** Step a preset by its calendar unit, or a custom range by its own length.
 * A preset's live occurrence runs through today; earlier ones are complete. */
export function stepPeriod(
  period: Period,
  today: string,
  current: URLSearchParams,
  direction: -1 | 1,
): URLSearchParams | null {
  const next = new URLSearchParams(current);
  next.delete("start");
  next.delete("end");
  next.delete("period_start");
  if (period.key === "custom") {
    const start = parseDay(period.start)!;
    const end = parseDay(period.end)!;
    const range = adjacentDays(start, end, direction);
    if ((direction === 1 && range.start > today) || !customRange(range.start, range.end)) return null;
    next.set("start", range.start);
    next.set("end", range.end);
    return next;
  }

  const step = period.key === "this-quarter" ? 3 : period.key === "this-year" || period.key === "last-12-months" ? 12 : 1;
  const target = addToMonth(monthOf(period.start), step * direction);
  if (!parseDay(`${target}-01`)) return null;
  if (step === 1) {
    if (target > monthOf(today)) return null;
    const lastMonth = addToMonth(monthOf(today), -1);
    if (target >= lastMonth) return paramsForMonth(target, today, current);
    next.set("period", "last-month");
    next.set("period_start", `${target}-01`);
    return next;
  }

  if (direction === 1 && !period.anchored) return null;
  const live = resolvePeriod(new URLSearchParams({ period: period.key }), today);
  if (`${target}-01` < live.start) next.set("period_start", `${target}-01`);
  return next;
}

/** How a range is named in the subtitle: "November 1 to November 17, 2026",
 * "October 2026" for one whole month, "December 1, 2025 to March 3, 2026"
 * across years. */
export function describeRange({ start, end }: DayRange): string {
  const s = parseDay(start);
  const e = parseDay(end);
  if (!s || !e) return `${start} to ${end}`;
  const day = (x: Ymd) => `${LONG_MONTHS[x.m - 1]} ${x.d}`;
  if (s.y === e.y && s.m === e.m && s.d === 1 && isMonthEnd(e)) return `${LONG_MONTHS[s.m - 1]} ${s.y}`;
  if (start === end) return `${day(s)}, ${s.y}`;
  if (s.y === e.y) return `${day(s)} to ${day(e)}, ${e.y}`;
  return `${day(s)}, ${s.y} to ${day(e)}, ${e.y}`;
}

/** The previous period's name in "$46.30 more than October": its month when
 * it lies in one month (with the year when that is not this year), its year
 * when it starts on January 1, otherwise "the period before". */
export function previousName({ start, end }: DayRange, today: string): string {
  const s = parseDay(start);
  const e = parseDay(end);
  const thisYear = parseDay(today)?.y;
  if (!s || !e) return "the period before";
  if (s.y === e.y && s.m === e.m) {
    return s.y === thisYear ? LONG_MONTHS[s.m - 1] : `${LONG_MONTHS[s.m - 1]} ${s.y}`;
  }
  if (s.y === e.y && s.m === 1 && s.d === 1) return String(s.y);
  return "the period before";
}

/** The most months the chart asks for: the route's largest `limit`. */
export const MAX_CHART_MONTHS = 200;

/** The months the chart shows for a period: the twelve ending with the
 * period's last month, or every month of a longer period (at most the last
 * MAX_CHART_MONTHS). */
export function chartMonths(period: DayRange): string[] {
  const last = monthOf(period.end);
  const first = monthOf(period.start);
  const twelveBack = addToMonth(last, -11);
  let start = first < twelveBack ? first : twelveBack;
  if (start < addToMonth(last, -(MAX_CHART_MONTHS - 1))) start = addToMonth(last, -(MAX_CHART_MONTHS - 1));
  const months: string[] = [];
  for (let month = start; month <= last; month = addToMonth(month, 1)) months.push(month);
  return months;
}

/** The address for a month chosen on the chart: this month and last month
 * by name, any other month as a custom range. Other parameters stay. */
export function paramsForMonth(month: string, today: string, current: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(current);
  next.delete("start");
  next.delete("end");
  next.delete("period_start");
  const thisMonth = monthOf(today);
  if (month === thisMonth) {
    next.delete("period");
  } else if (month === addToMonth(thisMonth, -1)) {
    next.set("period", "last-month");
  } else {
    const range = monthRange(month);
    next.set("period", "custom");
    next.set("start", range.start);
    next.set("end", range.end);
  }
  return next;
}

/** "Nov" and, for January or the chart's first month, the year: "Jan 2026". */
export function monthLabel(month: string, withYear: boolean): string {
  const name = LONG_MONTHS[Number(month.slice(5, 7)) - 1]?.slice(0, 3) ?? month;
  return withYear ? `${name} ${month.slice(0, 4)}` : name;
}

/** "November 2026" for a month "2026-11". */
export function longMonth(month: string): string {
  const name = LONG_MONTHS[Number(month.slice(5, 7)) - 1] ?? month;
  return `${name} ${month.slice(0, 4)}`;
}
