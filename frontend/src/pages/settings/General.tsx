import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { configQuery } from "../../lib/config";
import { cn } from "../../lib/utils";
import { QueryState } from "../../components/QueryState";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { Saved, selectClass, useSaveConfig, type ConfigOut } from "./saveConfig";
import Reachability from "./Reachability";
import AttentionWindowCard, { ScheduleWindowCard } from "./AttentionWindow";

/** IANA zones the browser knows, for the time zone suggestions. UTC first:
 * some engines leave it out of supportedValuesOf. */
function knownTimeZones(): string[] {
  const zones = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : [];
  return ["UTC", ...zones.filter((z) => z !== "UTC")];
}

function browserTimeZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch {
    return null;
  }
}

function TimeZoneCard({ initial }: { initial: ConfigOut }) {
  const [zone, setZone] = useState(initial.values.timezone);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const browserZone = browserTimeZone();
  const trimmed = zone.trim();

  return (
    <Card>
      <CardTitle>Time zone</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        The household's time zone decides what "today" is: when a bill is due or late, the
        week of upcoming bills, net worth for today, and when a price or a bank feed is stale.
        The Purser UI also shows times (sign-ins, fetches, the audit log) in it. Scheduled
        jobs keep running at their UTC times, and timestamps are stored in UTC.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-48 flex-1 space-y-1">
          <Label htmlFor="household-timezone">Household time zone</Label>
          <Input
            id="household-timezone"
            list="household-timezone-options"
            value={zone}
            onChange={(e) => setZone(e.target.value)}
            placeholder="e.g. America/New_York"
          />
          <datalist id="household-timezone-options">
            {knownTimeZones().map((z) => (
              <option key={z} value={z} />
            ))}
          </datalist>
        </div>
        {browserZone && browserZone !== trimmed && (
          <Button variant="outline" onClick={() => setZone(browserZone)}>
            Use {browserZone}
          </Button>
        )}
        <Button
          disabled={save.isPending || !trimmed}
          onClick={() => {
            setError(null);
            save.mutate({ timezone: trimmed });
          }}
        >
          Save
        </Button>
      </div>
      <Saved visible={save.isSuccess} />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

type AutoMatch = ConfigOut["values"]["auto_match"];

/** The entry match window's range (decision 222): whole days, 0 to 14. */
const ENTRY_MATCH_MAX_DAYS = 14;

function MatchingCard({ initial }: { initial: ConfigOut }) {
  const [mode, setMode] = useState<AutoMatch>(initial.values.auto_match);
  const [windowDays, setWindowDays] = useState(initial.values.transfer_window_days);
  // Text while it is typed; sent as an integer.
  const [entryDays, setEntryDays] = useState(String(initial.values.entry_match_days));
  const entryDaysValid = /^\d{1,2}$/.test(entryDays.trim()) && Number(entryDays) <= ENTRY_MATCH_MAX_DAYS;
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const modeId = useId();
  const windowId = useId();
  const entryId = useId();

  return (
    <Card>
      <CardTitle>When a bank transaction arrives for something Purser already recorded</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        The other side of a transfer, a scheduled bill, a transaction you entered by hand, a split
        entry. A match is certain when nothing else reads the bank transaction another way: for a transfer, the
        exact opposite amount with a transfer word or a rule; for a scheduled bill, the payee, the
        date and an amount the schedule&apos;s own Amount setting allows (the exact
        amount for a fixed bill unless you change it, any amount for an estimate); for a
        transaction you entered by hand, exactly its amount inside the days set below, when the
        entry and the bank transaction are each other&apos;s only fit (its payee plays no part). Anything else
        waits as a card. A scheduled bill matched at another amount than the scheduled one is
        listed in Needs attention under Done for you, where you can send it back to review. A
        bank transaction for a transfer you recorded
        yourself is added to it when it is the only one of that amount within the transfer window;
        under Recommend it waits for your approval too.
      </p>
      <p className="mb-4 text-sm text-muted-foreground">
        Two bank transactions of exactly opposite amounts on two of your accounts are paired as a transfer
        when they are at most this many days apart (5 by default): linked on their own when
        certain, otherwise recommended. Those up to 7 days apart are recommended, not linked on
        their own, unless a transfer rule you made covers them. In the register you can link any
        two transactions yourself, whatever their dates.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor={modeId}>Matching</Label>
          <select
            id={modeId}
            className={selectClass}
            value={mode}
            onChange={(e) => setMode(e.target.value as AutoMatch)}
          >
            <option value="when_certain">Match on its own when certain</option>
            <option value="recommend">Recommend (needs approval)</option>
          </select>
        </div>
        <div className="space-y-1">
          <Label htmlFor={windowId}>Transfer window</Label>
          <select
            id={windowId}
            className={selectClass}
            value={windowDays}
            onChange={(e) => setWindowDays(Number(e.target.value))}
          >
            {[0, 1, 2, 3, 4, 5, 6, 7].map((n) => (
              <option key={n} value={n}>
                {n === 0 ? "same day" : n === 1 ? "up to 1 day apart" : `up to ${n} days apart`}
              </option>
            ))}
          </select>
        </div>
        <div className="space-y-1">
          <Label htmlFor={entryId}>Match a manual transaction to a bank transaction within (days)</Label>
          <Input
            id={entryId}
            className="w-24"
            type="number"
            inputMode="numeric"
            min={0}
            max={ENTRY_MATCH_MAX_DAYS}
            step={1}
            aria-invalid={!entryDaysValid}
            aria-describedby={`${entryId}-help`}
            value={entryDays}
            onChange={(e) => setEntryDays(e.target.value)}
          />
        </div>
        <Button
          disabled={save.isPending || !entryDaysValid}
          onClick={() => {
            setError(null);
            save.mutate({
              auto_match: mode,
              transfer_window_days: windowDays,
              entry_match_days: Number(entryDays),
            });
          }}
        >
          Save
        </Button>
      </div>
      <p id={`${entryId}-help`} className="mt-2 text-sm text-muted-foreground">
        A manual transaction matches the only bank transaction on its account with exactly its amount
        inside this many days (0 to {ENTRY_MATCH_MAX_DAYS}; 5 by default).
      </p>
      <Saved visible={save.isSuccess} />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

function LinksCard({ initial }: { initial: ConfigOut }) {
  const [grafanaUrl, setGrafanaUrl] = useState(initial.values.grafana_url ?? "");
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const grafanaId = useId();

  return (
    <Card>
      <CardTitle>Links</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Grafana base URL for dashboard deep links on tool responses. Leave blank to omit links.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-48 flex-1 space-y-1">
          <Label htmlFor={grafanaId}>Grafana URL</Label>
          <Input
            id={grafanaId}
            type="url"
            value={grafanaUrl}
            onChange={(e) => setGrafanaUrl(e.target.value)}
            placeholder="https://grafana.example.com"
          />
        </div>
        <Button
          disabled={save.isPending}
          onClick={() => {
            setError(null);
            save.mutate({ grafana_url: grafanaUrl.trim() || null });
          }}
        >
          Save
        </Button>
      </div>
      <Saved visible={save.isSuccess} />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}


function UpdateChecksCard({ enabled }: { enabled: boolean }) {
  const id = useId();
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);

  return (
    <Card>
      <CardTitle>Server updates</CardTitle>
      <div className="flex items-center justify-between gap-3">
        <Label htmlFor={id}>Check GitHub for new versions</Label>
        <button
          id={id}
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-describedby={`${id}-help`}
          disabled={save.isPending}
          className={cn(
            "inline-flex h-5 w-9 shrink-0 items-center rounded-full p-0.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-70",
            enabled ? "justify-end bg-primary" : "justify-start bg-muted-foreground",
          )}
          onClick={() => {
            setError(null);
            save.mutate({ update_checks_enabled: !enabled });
          }}
        >
          <span aria-hidden="true" className="size-4 rounded-full bg-card" />
        </button>
      </div>
      <p id={`${id}-help`} className="mt-2 text-sm text-muted-foreground">
        Purser checks once a day. Administrators see a release notes link in the sidebar when a newer version is available.
      </p>
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

/** Settings -> General (#542): how Purser is reached (first: it decides who
 * can open Purser at all, #771), then how the household's ledger behaves and
 * how it is shown. Admin-only, like every GET/PUT /config section. */
export default function General() {
  const config = useQuery(configQuery);

  return (
    <div className="space-y-6">
      <Reachability />
      {config.data ? (
        <>
          <TimeZoneCard initial={config.data} />
          <UpdateChecksCard enabled={config.data.values.update_checks_enabled} />
          <MatchingCard initial={config.data} />
          <AttentionWindowCard initial={config.data} />
          <ScheduleWindowCard initial={config.data} />
          <LinksCard initial={config.data} />
        </>
      ) : (
        <QueryState query={config} what="settings" />
      )}
    </div>
  );
}
