import { assetClassColor, assetClassLabel } from "../lib/labels";

export type BarClass = { class: string; bar_share: string | null };

/** The asset mix as one bar (#1345, decision 349): each class with a
 * positive value at its `bar_share`, the server's share of the positive
 * classes' sum, so the bar is full and never draws a negative length. A
 * class with no `bar_share` (negative cash) is not drawn; its table row
 * shows it. Only the pixel positions are numbers here. */
export function AssetMixBar({ classes, className, label = "Asset mix" }: {
  classes: readonly BarClass[];
  className?: string;
  /** The bar's name, before its classes: "Asset mix", or "Target" for a target's bar. */
  label?: string;
}) {
  const drawn = classes.filter((c) => c.bar_share != null && Number(c.bar_share) > 0);
  let x = 0;
  return (
    <svg role="img" viewBox="0 0 1000 28" preserveAspectRatio="none" className={className}
      aria-label={`${label}: ${drawn.map((c) => `${assetClassLabel(c.class)} ${c.bar_share}%`).join(", ")}`}>
      {drawn.map((c) => {
        const width = Number(c.bar_share) * 10;
        const rect = <rect key={c.class} data-class={c.class} x={x} y={0} width={width} height={28} fill={assetClassColor(c.class)} />;
        x += width;
        return rect;
      })}
    </svg>
  );
}
