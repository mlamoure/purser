/* Tooltips (#1114, decision 210): one component, three kinds, on Radix's
 * Tooltip for the behaviour, instead of the browser's `title`:
 *
 * - `Hint`: a dark chip with a name or one short sentence (an icon button, a
 *   small badge, a button's consequence).
 * - `Explainer`: a card saying what a word on the page means: its name, what
 *   it is, and an optional muted last line for what the person can do.
 * - `DetailCard`: a wider card with the figures behind one figure (a split's
 *   lines), any content that is not a control.
 *
 * Every kind opens after HOVER_OPEN_MS on hover and at once when the pointer
 * moves on from another tooltip, stays open while the pointer is on it, opens
 * on keyboard focus, closes with Escape and flips at the window's edge. Put
 * one `TooltipProvider` at the root (main.tsx, and the tests' render).
 *
 * A screen reader hears the words once, by one route: by default the open
 * tooltip describes its trigger (Radix's aria-describedby); `announced` says
 * the trigger already carries them (its name, or sr-only text in it), so the
 * tooltip stays visual. A detail card is always visual: its trigger names
 * its figures. A trigger that is not a control and whose words are not on the
 * page otherwise takes `focusable`, so a keyboard reaches it.
 *
 * A chart's day card (#1143) is a `FollowCard`: the detail card's surface
 * without a trigger, placed by the chart under its crosshair. */

import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import * as RadixTooltip from "@radix-ui/react-tooltip";
import { cn } from "../lib/utils";

/** How long the pointer rests on a trigger before its tooltip (or a row's
 * History preview) opens. */
export const HOVER_OPEN_MS = 300;

export function TooltipProvider({ children }: { children: React.ReactNode }) {
  return (
    <RadixTooltip.Provider delayDuration={HOVER_OPEN_MS} skipDelayDuration={HOVER_OPEN_MS}>
      {children}
    </RadixTooltip.Provider>
  );
}

type TriggerProps = {
  /** The element the tooltip belongs to: one element that takes a ref (a
   * `<Button>`, a `<Badge>`, a `<span>`). */
  children: React.ReactElement;
  side?: "top" | "right" | "bottom" | "left";
  align?: "start" | "center" | "end";
  /** Make a trigger that is not a control reachable by Tab, with a focus ring. */
  focusable?: boolean;
  /** The trigger already says these words to a screen reader. */
  announced?: boolean;
  /** Open on a tap too, for words a touch screen has no other way to read. The
   * tap does nothing else: a row under the trigger neither opens nor closes.
   * Nor does a tooltip of that row open beside this one. */
  clickToOpen?: boolean;
};

const FOCUSABLE = "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring";

function Tip({
  children,
  side = "top",
  align = "center",
  focusable = false,
  announced = false,
  clickToOpen = false,
  label,
  className,
  content,
}: TriggerProps & { label?: string; className: string; content: React.ReactNode }) {
  const [open, setOpen] = React.useState(false);
  const trigger = announced ? <Undescribed>{children}</Undescribed> : children;
  return (
    <RadixTooltip.Root open={clickToOpen ? open : undefined} onOpenChange={clickToOpen ? setOpen : undefined}>
      <RadixTooltip.Trigger
        asChild
        {...(focusable ? { tabIndex: 0, className: FOCUSABLE } : {})}
        {...(clickToOpen && {
          onPointerMove: (event: React.PointerEvent) => event.stopPropagation(),
          onFocus: (event: React.FocusEvent) => event.stopPropagation(),
          onClick: (event: React.MouseEvent) => {
            event.preventDefault();
            event.stopPropagation();
            setOpen(true);
          },
        })}
      >
        {trigger}
      </RadixTooltip.Trigger>
      <RadixTooltip.Portal>
        <RadixTooltip.Content
          side={side}
          align={align}
          sideOffset={6}
          collisionPadding={8}
          aria-hidden={announced || undefined}
          aria-label={announced ? undefined : label}
          className={cn("tooltip-in z-50 max-w-[calc(100vw-16px)]", className)}
        >
          {content}
        </RadixTooltip.Content>
      </RadixTooltip.Portal>
    </RadixTooltip.Root>
  );
}

/** Passes the trigger's props on to its element, but not the description
 * Radix adds while the tooltip is open: the element already says the words. */
function Undescribed({
  "aria-describedby": _radix,
  ...props
}: React.HTMLAttributes<HTMLElement> & { children: React.ReactElement; ref?: React.Ref<HTMLElement> }) {
  return <Slot {...props} />;
}

/** A name or one short sentence, as a dark chip. With no text the trigger
 * stands alone (a hint that applies only sometimes). */
export function Hint({ text, ...props }: TriggerProps & { text: string | null | undefined }) {
  if (!text) return props.children;
  return (
    <Tip
      {...props}
      className="w-max max-w-60 rounded-md bg-foreground px-[9px] py-1.5 text-xs font-medium leading-4 text-background shadow-md"
      content={text}
    />
  );
}

/** The card surface the Explainer and the Detail card share, of the same
 * family as MenuContent and PopoverContent. */
const CARD = "rounded-lg border border-border bg-card text-[13px] leading-5 text-foreground shadow-lg";

/** The Detail card's surface and padding. */
const DETAIL = cn(CARD, "px-4 pb-3 pt-3.5");

/** What a word on the page means: its name, what it is, and what the person
 * can do about it (muted, optional). */
export function Explainer({
  name,
  body,
  action,
  ...props
}: TriggerProps & { name: string; body: string; action?: string }) {
  return (
    <Tip
      {...props}
      label={[`${name}.`, body, action].filter(Boolean).join(" ")}
      className={cn(CARD, "flex w-72 flex-col gap-1.5 px-3.5 py-3")}
      content={
        <>
          <span className="font-semibold">{name}</span>
          <span>{body}</span>
          {action && <span className="text-muted-foreground">{action}</span>}
        </>
      }
    />
  );
}

/** The figures behind one figure, as a wider card. Visual only: its trigger
 * carries the same words for a screen reader. */
export function DetailCard({
  card,
  ...props
}: Omit<TriggerProps, "announced"> & { card: React.ReactNode }) {
  return (
    <Tip
      {...props}
      announced
      align={props.align ?? "start"}
      side={props.side ?? "bottom"}
      className={cn(DETAIL, "w-[348px]")}
      content={card}
    />
  );
}

/** A Detail card that a chart places itself, under its crosshair (#1143):
 * no trigger, out of the page flow (the chart's plot box positions it), the
 * pointer passes through it, and it is visual only, because the chart's
 * header row says the day. One element for the chart's life: moving to
 * another day re-renders it in place (`hidden` with nothing to show), so it
 * never flickers or replays an entrance. */
export function FollowCard({
  left,
  top,
  width,
  hidden,
  pinned = false,
  children,
}: {
  left: number;
  top: number;
  width: number;
  hidden: boolean;
  /** Kept open by a click until Esc or a click elsewhere (#1442). */
  pinned?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div
      aria-hidden="true"
      data-testid="chart-day-card"
      data-pinned={pinned || undefined}
      className={cn(DETAIL, "pointer-events-none absolute z-30", hidden ? "hidden" : "flex flex-col gap-1")}
      style={{ left, top, width }}
    >
      {children}
    </div>
  );
}
