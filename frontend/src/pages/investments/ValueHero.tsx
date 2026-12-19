import { useQuery } from "@tanstack/react-query";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { Card } from "../../components/ui";
import { cn } from "../../lib/utils";
import { formatMoney, moneySign } from "../../lib/money";
import {
  PERIOD_OPTIONS,
  periodPhrase,
  rateText,
  toneClass,
  addedText,
  viewQuery,
  type PerformanceView,
  type PerformanceScope,
  type Period,
} from "../../lib/performance";
import { LegendItem, PUT_IN_HINT, PUT_IN_LABEL } from "../../components/ChartLegend";
import { PerformanceChart } from "./PerformanceChart";
import { Pickable } from "../../agent-ui/Pickable";
import { figureAnchor, performanceChartAnchor } from "../../agent-ui/performanceAnchors";

/** The Holdings tab's hero (#1344): the total at the period's end, what was
 * gained in the period after what was added, the period chips, and the
 * value against "Starting value plus money added". The same read as the
 * Performance tab (`chart=true`, decision 332); every figure is the
 * server's. */
export function ValueHero({ scope, view, onPeriod, currency = "USD" }: {
  scope: PerformanceScope;
  view: PerformanceView;
  onPeriod: (period: Period) => void;
  currency?: string;
}) {
  const asked = { ...view, start: "" };
  const query = useQuery(viewQuery(scope, asked));
  const chart = query.data
    ? performanceChartAnchor(scope, query.data.period, [], "value", ["value", "starting value plus money added"])
    : undefined;
  return (
    <Pickable anchor={chart} label="Chart · Investments value">
    <Card role="region" aria-label="Value" className="space-y-1">
      <QueryState query={query} what="the value">
        {(data) => {
          const fig = data.figures;
          const gained = fig ? formatMoney(fig.gain, { currency, signDisplay: "always" }) : null;
          const verb = fig && moneySign(fig.gain) < 0 ? "lost" : "gained";
          return (
            <>
            <PerformanceChart
              data={data}
              benchmarks={false}
              currency={currency}
              stale={query.isPlaceholderData}
              height={170}
              label="Value over the period against the starting value plus money added"
              heading={
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className={cn("min-w-0 transition-opacity", query.isPlaceholderData && "opacity-50")}
                    aria-busy={query.isPlaceholderData || undefined} data-stale={query.isPlaceholderData || undefined}>
                    <div className="text-[13px] text-muted-foreground">Total value</div>
                    <div className="text-3xl font-bold tracking-tight">{formatMoney(fig?.end_value, { currency })}</div>
                    {fig && (
                      <Pickable anchor={figureAnchor("your_gain", scope, asked)} label={`Your gain · ${gained}`}>
                      <div className="mt-1 text-sm">
                        <span className={toneClass(fig.gain)}>
                          {gained}
                          {fig.your_return.value != null && ` (${rateText(fig.your_return)})`}
                        </span>{" "}
                        <span className="text-muted-foreground">
                          {verb} {periodPhrase(data, view.period, !!view.end)}, {addedText(fig.money_added, currency)}
                        </span>
                      </div>
                      </Pickable>
                    )}
                  </div>
                  <Segmented label="Period" options={PERIOD_OPTIONS} value={view.period} onChange={onPeriod} />
                </div>
              }
            />
            <div className="flex flex-wrap gap-x-4 gap-y-1 pt-1 text-xs text-muted-foreground">
              <LegendItem color="var(--color-primary)">Value</LegendItem>
              <LegendItem color="var(--color-muted-foreground)" dashed hint={PUT_IN_HINT}>{PUT_IN_LABEL}</LegendItem>
            </div>
            </>
          );
        }}
      </QueryState>
    </Card>
    </Pickable>
  );
}
