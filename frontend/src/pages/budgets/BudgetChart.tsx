/* The Budgets page's one chart (#706): a horizontal bar per top-most line,
 * budget as the track, actual as the fill, scheduled bills still to come as a
 * lighter segment after it, and a tick where spending would be if it kept
 * pace with the period. Custom SVG like the other charts, painted only with
 * theme tokens so both colour schemes work; the lines table below is its
 * accessible equivalent, and each bar's row shows its amounts as a Hint on
 * hover (visual only: the svg is one image to a screen reader). */

import type { ComponentProps, ReactNode } from "react";
import { usePickable } from "../../agent-ui/Pickable";
import { budgetLineLabel } from "../../agent-ui/labels";
import type { Anchor } from "../../agent-ui/types";
import { formatMoney, moneySign } from "../../lib/money";
import { useWidth } from "../../lib/useWidth";
import { Hint } from "../../components/Tooltip";
import { chartBars, stateLabel, type BudgetChartBar, type BudgetChartOut } from "./model";

const GROUP_H = 26;
const ROW_H = 44;
const BAR_Y = 20;
const BAR_H = 12;
const CHAR_W = 7; // a rough width of one 12px character, for shortening names

const whole = (value: string | null | undefined) => formatMoney(value, { places: 0 });

function shorten(text: string, chars: number): string {
  return text.length <= chars ? text : `${text.slice(0, Math.max(1, chars - 1))}…`;
}

/** The words a bar's tooltip and the chart summary use. */
export function barDescription(line: BudgetChartBar, name: string): string {
  const income = line.kind === "income";
  const parts = [`${name}: ${formatMoney(line.actual)} ${income ? "received" : "spent"} of ${formatMoney(line.budget)}`];
  if (moneySign(line.scheduled_remaining) > 0)
    parts.push(`${formatMoney(line.scheduled_remaining)} scheduled to come`);
  if (line.expected_to_date != null) parts.push(`${formatMoney(line.expected_to_date)} expected by today`);
  const state = stateLabel(line);
  if (state) parts.push(state.text.toLowerCase());
  return parts.join(", ");
}

function BudgetBar({
  anchor,
  label,
  hint,
  ...props
}: ComponentProps<"g"> & { anchor?: Anchor; label: string; hint: string }) {
  const pickable = usePickable<SVGGElement>(anchor, label);
  return (
    <Hint announced align="start" text={hint}>
      <g {...props} {...pickable.props} />
    </Hint>
  );
}

/** Draws the budget chart read (#1333): its groups, bars, counts and legend
 * facts are the server's; only the geometry is worked out here. */
export function BudgetChart({
  chart,
  period,
  anchorContext,
}: {
  chart: BudgetChartOut;
  /** The period in words, for the summary: "November 2026". */
  period: string;
  anchorContext?: { budgetId: string; period: string };
}) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const shown = chart.groups.filter((g) => g.bars.length > 0);
  const all = shown.flatMap((g) => g.bars);
  if (all.length === 0) return null;
  const headed = shown.length > 1;
  // One scale for every bar, so the over-budget overhang compares across lines.
  const bars = new Map(chartBars(all, width).map((b) => [b.line, b]));

  let y = 0;
  const rows: ReactNode[] = [];
  for (const group of shown) {
    if (headed) {
      rows.push(
        <text key={`h:${group.label}`} x={0} y={y + 16} fontSize={11} fontWeight={600} className="fill-muted-foreground">
          {group.label}
        </text>,
      );
      y += GROUP_H;
    }
    for (const line of group.bars) {
      const bar = bars.get(line)!;
      const label = line.name;
      const over = line.kind === "expense" && line.state === "over";
      const projected = line.kind === "expense" && line.state === "projected_over";
      const fill = over ? "var(--color-destructive)" : "var(--color-primary)";
      const amounts = `${whole(line.actual)} of ${whole(line.budget)}`;
      const nameChars = Math.floor((width - amounts.length * CHAR_W - 16) / CHAR_W);
      const beyond = Math.max(bar.actual, bar.scheduledEnd) > bar.track + 0.5;
      rows.push(
        <BudgetBar
          key={line.category}
          anchor={anchorContext ? {
            kind: "budget_line",
            budget_id: anchorContext.budgetId,
            category: line.category,
            period: anchorContext.period,
          } : undefined}
          label={budgetLineLabel(label, anchorContext?.period ?? period)}
          hint={barDescription(line, label)}
          transform={`translate(0 ${y})`}
          data-testid="budget-bar"
          data-category={line.category}
          data-state={line.state}
        >
            {/* The whole row takes the pointer, so its Hint opens beside a short bar too. */}
            <rect x={0} y={0} width={width} height={ROW_H - 4} fill="transparent" />
            <text x={0} y={13} fontSize={12} fill="currentColor">
              {shorten(label, nameChars)}
            </text>
            <text
              x={width}
              y={13}
              fontSize={12}
              textAnchor="end"
              className={over ? "fill-destructive" : "fill-muted-foreground"}
            >
              {amounts}
            </text>
            {/* The track: the budget. A zero budget has none. */}
            <rect
              data-part="track"
              x={0}
              y={BAR_Y}
              width={Math.max(bar.track, 0)}
              height={BAR_H}
              rx={3}
              fill="var(--color-muted)"
              stroke="var(--color-muted-foreground)"
              strokeOpacity={0.35}
            />
            {bar.scheduledEnd > bar.actual && (
              <rect
                data-part="scheduled"
                x={bar.actual}
                y={BAR_Y}
                width={bar.scheduledEnd - bar.actual}
                height={BAR_H}
                fill={projected ? "var(--color-warning)" : fill}
                fillOpacity={projected ? 0.55 : 0.35}
              />
            )}
            {bar.actual > 0 && (
              <rect data-part="actual" x={0} y={BAR_Y} width={bar.actual} height={BAR_H} rx={3} fill={fill} />
            )}
            {/* Where the budget ends, when the bar runs past it. */}
            {beyond && bar.track > 0 && (
              <line
                x1={bar.track}
                x2={bar.track}
                y1={BAR_Y - 3}
                y2={BAR_Y + BAR_H + 3}
                stroke="var(--color-foreground)"
                strokeWidth={1.5}
              />
            )}
            {bar.tick != null && (
              <line
                data-part="pace"
                x1={bar.tick}
                x2={bar.tick}
                y1={BAR_Y - 4}
                y2={BAR_Y + BAR_H + 4}
                stroke="var(--color-foreground)"
                strokeWidth={2}
                strokeLinecap="round"
                strokeDasharray="3 2"
              />
            )}
        </BudgetBar>,
      );
      y += ROW_H;
    }
  }

  const { bars: lineCount, over: overCount, projected_over: projectedCount } = chart.counts;
  const summary =
    `Budget against actual, ${period}: ${lineCount} line${lineCount === 1 ? "" : "s"}` +
    (overCount ? `, ${overCount} over` : "") +
    (projectedCount ? `, ${projectedCount} projected to go over` : "") +
    ". The table below lists every amount.";
  const { paced, scheduled } = chart.legend;
  const projectedAny = projectedCount > 0;
  // A bar that runs past its budget gets a tick where the budget ends.
  const beyondAny = [...bars.values()].some(
    (bar) => bar.track > 0 && Math.max(bar.actual, bar.scheduledEnd) > bar.track + 0.5,
  );

  return (
    <figure className="m-0">
      <div ref={ref} className="w-full">
        <svg
          width={width}
          height={y}
          viewBox={`0 0 ${width} ${y}`}
          role="img"
          aria-label={summary}
          className="block overflow-visible"
        >
          {rows}
        </svg>
      </div>
      <figcaption className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block h-2.5 w-4 rounded-sm border border-border bg-muted" />
          Budget
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block h-2.5 w-4 rounded-sm bg-primary" />
          Actual
        </span>
        {scheduled && (
          <span className="inline-flex items-center gap-1.5">
            <span aria-hidden="true" className="inline-block h-2.5 w-4 rounded-sm bg-primary/35" />
            Scheduled to come
          </span>
        )}
        {paced && (
          <span className="inline-flex items-center gap-1.5">
            <span aria-hidden="true" className="inline-block h-3 w-0 border-l-2 border-dashed border-foreground" />
            Where spending would be at an even pace
          </span>
        )}
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block h-2.5 w-4 rounded-sm bg-destructive" />
          Over budget
        </span>
        {projectedAny && (
          <span className="inline-flex items-center gap-1.5">
            <span aria-hidden="true" className="inline-block h-2.5 w-4 rounded-sm bg-warning/55" />
            Projected over: scheduled bills would take it past the budget
          </span>
        )}
        {beyondAny && (
          <span className="inline-flex items-center gap-1.5">
            <span aria-hidden="true" className="inline-block h-3 w-0 border-l-[1.5px] border-foreground" />
            Where the budget ends, on a bar that runs past it
          </span>
        )}
      </figcaption>
    </figure>
  );
}
