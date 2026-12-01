/* Calendar-day helpers for the Overview cards (#826). Calendar days
 * stay "YYYY-MM-DD" strings and are computed in UTC, so no time zone moves a
 * day (see lib/dates.ts). */

const MONTHS = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];
const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const CALENDAR_DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

function parts(day: string): [number, number, number] | null {
  const m = CALENDAR_DAY.exec(day);
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
}

const iso = (y: number, m: number, d: number) =>
  `${String(y).padStart(4, "0")}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;

/** "2026-11-29" -> "Sunday, November 29, 2026". Anything else is returned as is. */
export function longDate(day: string): string {
  const p = parts(day);
  if (!p) return day;
  const [y, m, d] = p;
  const weekday = WEEKDAYS[new Date(Date.UTC(y, m - 1, d)).getUTCDay()];
  return `${weekday}, ${MONTHS[m - 1]} ${d}, ${y}`;
}

/** "2026-11-29" -> "November". */
export function monthName(day: string): string {
  const p = parts(day);
  return p ? MONTHS[p[1] - 1] : day;
}

/** "2026-12-01" -> "Dec 1": a day in a short list where the year is plain. */
export function shortDay(day: string): string {
  const p = parts(day);
  return p ? `${MONTHS[p[1] - 1].slice(0, 3)} ${p[2]}` : day;
}

/** The first day of the day's month: "2026-11-29" -> "2026-11-01". */
export function monthStart(day: string): string {
  const p = parts(day);
  return p ? iso(p[0], p[1], 1) : day;
}

/** The same day `months` months earlier, clamped to the end of a shorter
 * month: monthsBefore("2026-03-31", 1) is "2026-02-28". */
export function monthsBefore(day: string, months: number): string {
  const p = parts(day);
  if (!p) return day;
  const [y, m, d] = p;
  const index = y * 12 + (m - 1) - months;
  const year = Math.floor(index / 12);
  const month = (index % 12) + 1;
  const last = new Date(Date.UTC(year, month, 0)).getUTCDate();
  return iso(year, month, Math.min(d, last));
}
