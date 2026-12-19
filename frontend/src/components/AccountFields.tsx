/* Labelled account facts (#1489): a small label over its value, side by side,
 * in place of one sentence of facts. Only what is set shows: nothing says
 * "not set". The account page's header, the Accounts list and Settings ›
 * Connections say where an account's transactions come from with the same
 * two fields, Synced through (the provider) and Last synced (when, and how
 * long ago). */

import type { ReactNode } from "react";
import { useFormatTimestamp } from "../lib/clock";
import { relativeTime } from "../lib/relativeTime";
import { cn } from "../lib/utils";

/** A row of labelled facts, wrapping on a narrow screen. */
export function Fields({ children, className }: { children: ReactNode; className?: string }) {
  return <dl className={cn("flex flex-wrap items-end gap-x-7 gap-y-2", className)}>{children}</dl>;
}

/** One fact: its label over its value. */
export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">{label}</dt>
      <dd className="text-sm font-medium">{children}</dd>
    </div>
  );
}

/** When a connection last synced: the time in the household's zone and,
 * muted, how long ago ("Dec 18, 2026, 6:02 AM · 5 minutes ago"); "Not synced
 * yet" before the first sync. */
export function LastSynced({ at }: { at: string | null | undefined }) {
  const formatTimestamp = useFormatTimestamp();
  const ago = relativeTime(at);
  if (!at) return <>Not synced yet</>;
  return (
    <>
      {formatTimestamp(at)}
      {ago && <span className="font-normal text-muted-foreground"> · {ago}</span>}
    </>
  );
}
