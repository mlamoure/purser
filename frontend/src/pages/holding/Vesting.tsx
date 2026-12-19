import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation } from "react-router-dom";
import type { components } from "../../api/schema";
import { holdingLinkStyle, unvestedUnits } from "../../components/HoldingLinks";
import { QueryState } from "../../components/QueryState";
import { StatTile } from "../../components/StatTile";
import { Badge, Button, Card, CardTitle, Table, Td, Th } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { useSettledToday } from "../../lib/clock";
import { formatDate } from "../../lib/dates";
import { compareMoney, formatMoney, moneySign, sumMoney } from "../../lib/money";
import { cn } from "../../lib/utils";
import { fmtQuantity } from "../Positions";
import { NamedBy, Rename } from "./Name";
import { Pickable } from "../../agent-ui/Pickable";
import { lotAnchor } from "../../agent-ui/holdingAnchors";

type Award = components["schemas"]["AwardOut"];
type Vest = components["schemas"]["VestOut"];
type OpenLot = (id: string, trigger: HTMLButtonElement) => void;
const numeric = "text-right tabular-nums";
const muted = "text-xs text-muted-foreground";
const tile = "rounded-lg bg-muted/50 px-3 py-2";

export function Vesting({ accountId, symbol, currency, openLot }: {
  accountId: string;
  symbol: string;
  currency: string;
  openLot: OpenLot;
}) {
  const { hash } = useLocation();
  const section = useRef<HTMLDivElement>(null);
  const today = useSettledToday();
  const query = useQuery({
    queryKey: ["awards", accountId, symbol],
    queryFn: async () => {
      const { data, error } = await api.GET("/accounts/{account_id}/awards", {
        params: { path: { account_id: accountId }, query: { symbol, include_vests: true, include_zero: true } },
      });
      if (!data || error) throw new Error(errorDetail(error));
      return data;
    },
  });
  const hasAwards = !!query.data?.awards.length;
  useEffect(() => {
    if (hash === "#vesting" && hasAwards) section.current?.scrollIntoView?.();
  }, [hash, hasAwards]);
  const money = (value: string | null | undefined) => formatMoney(value, { currency });
  return (
    <QueryState query={query} what="vesting">
      {(data) => {
        const total = data.unvested.find((row) => row.symbol === symbol);
        if (!data.awards.length || !total) return null;
        const recorded = data.awards.flatMap((award) => award.vests?.filter((vest) => vest.status === "vested") ?? []);
        const vestedUnits = sumMoney(data.awards.map((award) => award.vested_quantity));
        const recordedUnits = sumMoney(recorded.map(vestUnits));
        const showValue = total.value != null && (total.complete || moneySign(total.units) > 0);
        return (
          <Card ref={section} id="vesting" role="region" aria-label="Vesting" className="space-y-4">
            <div>
              <CardTitle className="mb-0">Vesting</CardTitle>
              <p className={muted}>
                {data.awards.length} {data.awards.length === 1 ? "award" : "awards"}
                {data.capture && ` · broker's award list captured ${formatDate(data.capture.as_of)}`}
                {" · unvested units are not in net worth"}
              </p>
            </div>
            <div className="grid gap-3 sm:grid-cols-3">
              <StatTile className={tile} label="Unvested" value={`${unvestedUnits(total)} units`}
                hint={showValue ? `≈ ${money(total.value)} at ${money(total.price)}` : undefined} />
              <StatTile className={tile} label="Next vest" value={formatDate(total.next_vest_date)}
                hint={total.next_vest_units != null && (
                  <>{fmtQuantity(total.next_vest_units)} units{total.next_vest_value != null && ` ≈ ${money(total.next_vest_value)}`}</>
                )} />
              <StatTile className={tile} label="Vested so far" value={`${fmtQuantity(vestedUnits)} units`}
                hint={recorded.length > 0 && (
                  <>{compareMoney(recordedUnits, vestedUnits) < 0 && "From recorded vests · "}
                    {fmtQuantity(sumMoney(recorded.map((vest) => vest.vested_net)))} delivered as shares,{" "}
                    {fmtQuantity(sumMoney(recorded.map((vest) => vest.vested_withheld)))} withheld for tax</>
                )} />
            </div>
            {[...data.awards].sort((a, b) => Number(isFullyVested(a)) - Number(isFullyVested(b))).map((award) => (
              <AwardSchedule key={award.id} award={award} today={today} currency={currency} openLot={openLot}
                accountId={accountId} symbol={symbol} />
            ))}
          </Card>
        );
      }}
    </QueryState>
  );
}

function isFullyVested(award: Award) {
  return compareMoney(award.vested_quantity, award.granted_quantity) === 0;
}

function AwardSchedule({ award, today, currency, openLot, accountId, symbol }: {
  award: Award;
  accountId: string;
  symbol: string;
  today: string | null;
  currency: string;
  openLot: OpenLot;
}) {
  const [revealed, setRevealed] = useState(false);
  const rows = award.vests ?? [];
  const recorded = rows.filter((row) => row.status === "vested");
  const fullyVested = isFullyVested(award);
  const expanded = !fullyVested || revealed;
  const end = rows.at(-1)?.vest_date;
  const granted = `Granted ${formatDate(award.granted_on)} · ${fmtQuantity(award.granted_quantity)} units`;
  const money = (value: string | null | undefined) => formatMoney(value, { currency });
  const remaining = award.unvested_known ? fmtQuantity(award.unvested_quantity) : (
    moneySign(award.unvested_quantity) > 0 ? `at least ${fmtQuantity(award.unvested_quantity)}` : "unknown"
  );

  return (
    <section className="space-y-3 rounded-lg border border-border p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-x-2">
            <h3 className="text-sm font-semibold">{award.plan ?? "Equity award"}</h3>
            <NamedBy source={award.plan_source} on={award.created_at} />
            <Rename name={award.plan} what="award" save={async (plan) => {
              const { error } = await api.PATCH("/awards/{award_id}", { params: { path: { award_id: award.id } }, body: { plan } });
              if (error) throw new Error(errorDetail(error));
            }} />
          </div>
          <p className={muted}>
            {granted}
            {fullyVested ? ` · fully vested${end && rows.every((row) => row.status === "vested") ? ` ${formatDate(end)}` : ""}`
              : end ? ` · schedule through ${formatDate(end)}` : ""}
          </p>
        </div>
        {!fullyVested ? (
          <p className={muted}>{fmtQuantity(award.vested_quantity)} vested · {remaining} to come</p>
        ) : rows.length > 0 && (
          <Button type="button" variant="outline" size="sm" aria-expanded={expanded} onClick={() => setRevealed(!revealed)}>
            {expanded ? "Hide schedule" : "Show schedule"}
          </Button>
        )}
      </div>
      {expanded && rows.length > 0 && (
        <>
          <div className="flex gap-px sm:gap-1" aria-hidden="true">
            {rows.map((row) => (
              <span key={row.id} className={cn("h-2 flex-1 rounded-sm bg-muted", row.status === "vested" && "bg-primary",
                row.status === "scheduled" && row.vest_date === award.next_vest_date && "bg-card ring-1 ring-inset ring-primary")} />
            ))}
          </div>
          <Table aria-label={`${award.plan ?? "Award"} vest schedule`} scrollLabel="Scroll vest schedule"
            className="whitespace-nowrap max-sm:[&_td]:px-1.5 max-sm:[&_th]:px-1.5">
            <thead>
              <tr>
                <Th scope="col">Vest date</Th><Th scope="col" className={numeric}>Units</Th><Th scope="col">Status</Th>
                <Th scope="col" className={numeric}>Withheld for tax</Th><Th scope="col" className={numeric}>Delivered</Th>
                <Th scope="col" className={numeric}>Price at vest</Th><Th scope="col">Lot</Th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                // A vested row's lot is a lot to ask about (#1341 2c); an
                // award is neither a lot nor a holding.
                <Pickable key={row.id} anchor={row.lot_id ? lotAnchor(accountId, symbol, row.lot_id) : undefined}
                  label={`Lot · ${symbol} · vested ${formatDate(row.vest_date)}`}>
                <tr>
                  <Th scope="row" className="text-foreground">{formatDate(row.vest_date)}</Th>
                  <Td className={numeric}>{fmtQuantity(vestUnits(row))}</Td>
                  <Td><VestStatus vest={row} next={award.next_vest_date} today={today} /></Td>
                  <Td className={numeric}>{fmtQuantity(row.vested_withheld)}</Td>
                  <Td className={numeric}>{fmtQuantity(row.vested_net)}</Td>
                  <Td className={numeric}>{money(row.vested_fmv)}</Td>
                  <Td>{row.lot_id ? (
                    <button className={holdingLinkStyle} type="button"
                      onClick={(event) => openLot(row.lot_id!, event.currentTarget)}>{formatDate(row.vest_date)}</button>
                  ) : "—"}</Td>
                </tr>
                </Pickable>
              ))}
            </tbody>
            <tfoot className="font-semibold">
              <tr>
                <Th scope="row" className="text-foreground">Total</Th><Td className={numeric}>{fmtQuantity(sumMoney(rows.map(vestUnits)))}</Td>
                <Td /><Td className={numeric}>{fmtQuantity(sumMoney(recorded.map((row) => row.vested_withheld)))}</Td>
                <Td className={numeric}>{fmtQuantity(sumMoney(recorded.map((row) => row.vested_net)))}</Td><Td /><Td />
              </tr>
            </tfoot>
          </Table>
        </>
      )}
    </section>
  );
}

function vestUnits(vest: Vest) {
  return vest.status === "vested" ? vest.vested_gross ?? vest.quantity : vest.quantity;
}

function VestStatus({ vest, next, today }: { vest: Vest; next: string | null; today: string | null }) {
  if (vest.status === "vested") return <Badge variant="green">Vested</Badge>;
  if (vest.status === "forfeited") return <Badge>Forfeited</Badge>;
  if (!today) return null;
  if (vest.vest_date <= today) return <Badge variant="amber">Due, not recorded</Badge>;
  if (vest.vest_date !== next) return null;
  const days = (Date.parse(vest.vest_date) - Date.parse(today)) / 86_400_000;
  return <Badge className="border border-primary bg-card text-primary">Next · in {days} {days === 1 ? "day" : "days"}</Badge>;
}
