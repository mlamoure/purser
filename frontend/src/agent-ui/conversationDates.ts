import { useClock } from "../lib/clock";
import { addDays } from "../lib/dates";

export function useConversationDates() {
  const clock = useClock().data;
  const inZone = { timeZone: clock?.timezone };
  const dayFormat = new Intl.DateTimeFormat("en-CA", {
    ...inZone, year: "numeric", month: "2-digit", day: "2-digit",
  });
  const timeFormat = new Intl.DateTimeFormat("en-US", { ...inZone, hour: "numeric", minute: "2-digit" });
  const recentDayFormat = new Intl.DateTimeFormat("en-US", { ...inZone, month: "short", day: "numeric" });
  const day = (date: Date) => {
    const parts = Object.fromEntries(dayFormat.formatToParts(date).map(({ type, value }) => [type, value]));
    return `${parts.year}-${parts.month}-${parts.day}`;
  };
  const today = clock?.ledger_today ?? day(new Date());
  const yesterday = addDays(today, -1);
  const time = (date: string) => timeFormat.format(new Date(date)).replace(/[  ]/g, " ");
  const dayLabel = (iso: string) => {
    const date = new Date(iso);
    const key = day(date);
    return key === today ? "Today" : key === yesterday ? "Yesterday" : recentDayFormat.format(date);
  };
  return {
    dayKey: (iso: string) => day(new Date(iso)),
    dayLabel,
    time,
    listTime: (iso: string) => day(new Date(iso)) === today ? time(iso) : dayLabel(iso),
  };
}
