/* How long ago an instant was, in words ("2 hours ago", "yesterday"), for
 * a summary line where the exact time matters less than its age (the
 * Settings overview #827, the Overview's bank feed line #826). The one
 * helper for this: do not add another. Pages that list events keep the exact
 * timestamp (dates.ts). */

const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
  ["year", 365 * 24 * 3600],
  ["month", 30 * 24 * 3600],
  ["week", 7 * 24 * 3600],
  ["day", 24 * 3600],
  ["hour", 3600],
  ["minute", 60],
];

const format = new Intl.RelativeTimeFormat("en-US", { numeric: "auto" });

/** "just now", "14 minutes ago", "2 hours ago", "yesterday", "3 weeks ago".
 * null/"" or an unparseable string gives null; an instant ahead of `now`
 * (a clock a little out of step) reads as "just now". */
export function relativeTime(iso: string | null | undefined, now: number = Date.now()): string | null {
  if (!iso) return null;
  const at = new Date(iso).getTime();
  if (Number.isNaN(at)) return null;
  const seconds = Math.round((now - at) / 1000);
  if (seconds < 60) return "just now";
  for (const [unit, size] of UNITS) {
    if (seconds >= size) return format.format(-Math.floor(seconds / size), unit);
  }
  return "just now";
}

/** The newest of some instants (ISO strings), or null when there is none. */
export function latest(instants: (string | null | undefined)[]): string | null {
  let best: string | null = null;
  let bestAt = -Infinity;
  for (const iso of instants) {
    if (!iso) continue;
    const at = new Date(iso).getTime();
    if (!Number.isNaN(at) && at > bestAt) {
      best = iso;
      bestAt = at;
    }
  }
  return best;
}
