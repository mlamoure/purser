import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { configQuery } from "../../lib/config";
import { QueryState } from "../../components/QueryState";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { Saved, selectClass, useSaveConfig, type ConfigOut } from "./saveConfig";
import { PRICE_CHANGE_LABELS } from "../../lib/labels";
import Reachability from "./Reachability";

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

function TransfersCard({ initial }: { initial: ConfigOut }) {
  const [autoLink, setAutoLink] = useState(initial.values.transfer_auto_link);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const autoLinkId = useId();

  return (
    <Card>
      <CardTitle>Transfers</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Deterministic auto-linking: exact opposite amounts within the date window whose text
        names the transfer (keyword or counterparty account name) merge automatically — evented,
        badged in the register, one click to unlink. Amount-only pairs always stay confirm-first.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor={autoLinkId}>Auto-link strong pairs</Label>
          <select
            id={autoLinkId}
            className={selectClass}
            value={autoLink ? "on" : "off"}
            onChange={(e) => setAutoLink(e.target.value === "on")}
          >
            <option value="on">On (recommended)</option>
            <option value="off">Off — everything stays a candidate</option>
          </select>
        </div>
        <Button
          disabled={save.isPending}
          onClick={() => {
            setError(null);
            save.mutate({ transfer_auto_link: autoLink });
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

/** Whether a bank row that is certainly the other side of a split's account
 * line is attached on its own (#627, decision 180). Off by default: a wrong
 * attach leaves every balance right, so nothing would flag it; every case is
 * then a card in Needs attention, one click to attach. */
function SplitLinesCard({ initial }: { initial: ConfigOut }) {
  const [auto, setAuto] = useState(initial.values.split_backing_auto_attach);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const autoId = useId();

  return (
    <Card>
      <CardTitle>Split lines</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        When the bank row for a split&apos;s account line arrives (a 401(k) contribution days after
        the paycheck you split), Purser can ask you to attach it, or attach it on its own when it
        is certain: one posted row of exactly the line&apos;s amount near the split, fitting no
        other line, no transfer and no nearer paycheck. A wrong attach leaves every balance right,
        so nothing would flag it; Done for you lists each one with Undo.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor={autoId}>When a split line&apos;s row arrives</Label>
          <select
            id={autoId}
            className={selectClass}
            value={auto ? "on" : "off"}
            onChange={(e) => setAuto(e.target.value === "on")}
          >
            <option value="off">Ask me to attach (recommended)</option>
            <option value="on">Attach on its own when certain</option>
          </select>
        </div>
        <Button
          disabled={save.isPending}
          onClick={() => {
            setError(null);
            save.mutate({ split_backing_auto_attach: auto });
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

/** Price changes on fixed-amount bills (#715, decision 146): what counts as a
 * new price, how many charges must agree, and what new schedules do. */
function PriceChangesCard({ initial }: { initial: ConfigOut }) {
  const v = initial.values;
  const [minAmount, setMinAmount] = useState(v.price_change_min_amount);
  const [minPercent, setMinPercent] = useState(v.price_change_min_percent);
  const [confirmAfter, setConfirmAfter] = useState(v.price_change_confirm_after);
  const [mode, setMode] = useState(v.price_change_default);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveConfig(setError);
  const id = useId();

  return (
    <Card>
      <CardTitle>Price changes</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        When a fixed bill posts at a new amount. A change counts when it reaches either the
        amount or the percent of the bill.
      </p>
      <div className="flex flex-wrap items-end gap-3">
        <div className="space-y-1">
          <Label htmlFor={`${id}-amount`}>Smallest change</Label>
          <Input
            id={`${id}-amount`}
            className="w-24"
            inputMode="decimal"
            value={minAmount}
            onChange={(e) => setMinAmount(e.target.value)}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor={`${id}-percent`}>or percent</Label>
          <Input
            id={`${id}-percent`}
            className="w-20"
            inputMode="decimal"
            value={minPercent}
            onChange={(e) => setMinPercent(e.target.value)}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor={`${id}-repeat`}>Charges at the new price before alerting</Label>
          <select
            id={`${id}-repeat`}
            className={selectClass}
            value={confirmAfter}
            onChange={(e) => setConfirmAfter(Number(e.target.value))}
          >
            {[1, 2, 3, 4, 5, 6].map((n) => (
              <option key={n} value={n}>
                {n}
              </option>
            ))}
          </select>
        </div>
        <div className="space-y-1">
          <Label htmlFor={`${id}-mode`}>New schedules</Label>
          <select
            id={`${id}-mode`}
            className={selectClass}
            value={mode}
            onChange={(e) => setMode(e.target.value as typeof mode)}
          >
            {Object.entries(PRICE_CHANGE_LABELS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <Button
          disabled={save.isPending || !minAmount.trim() || !minPercent.trim()}
          onClick={() => {
            setError(null);
            save.mutate({
              price_change_min_amount: minAmount.trim(),
              price_change_min_percent: minPercent.trim(),
              price_change_confirm_after: confirmAfter,
              price_change_default: mode,
            });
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
          <TransfersCard initial={config.data} />
          <SplitLinesCard initial={config.data} />
          <PriceChangesCard initial={config.data} />
          <LinksCard initial={config.data} />
        </>
      ) : (
        <QueryState query={config} what="settings" />
      )}
    </div>
  );
}
