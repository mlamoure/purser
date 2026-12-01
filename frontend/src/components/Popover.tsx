/* An accessible popover (#981): Radix's Popover for the behaviour (focus in
 * and back, Escape, outside click, flipping near the window's edge), styled
 * like MenuContent in Menu.tsx: the same card, border, radius and shadow.
 * Used for a register row's history. */
import * as React from "react";
import * as RadixPopover from "@radix-ui/react-popover";
import { cn } from "../lib/utils";

/** The popover's root: holds open state. Put a `PopoverTrigger` and a
 * `PopoverContent` inside. */
export const Popover = RadixPopover.Root;

/** The button that opens the popover (`asChild` renders your own `<Button>`). */
export const PopoverTrigger = RadixPopover.Trigger;

/** Closes the popover (`asChild` renders your own button). */
export const PopoverClose = RadixPopover.Close;

export function PopoverContent({
  className,
  align = "end",
  sideOffset = 6,
  collisionPadding = 8,
  ...props
}: React.ComponentPropsWithoutRef<typeof RadixPopover.Content>) {
  return (
    <RadixPopover.Portal>
      <RadixPopover.Content
        align={align}
        sideOffset={sideOffset}
        collisionPadding={collisionPadding}
        className={cn(
          "z-50 rounded-lg border border-border bg-card text-sm text-foreground shadow-md outline-none",
          className,
        )}
        {...props}
      />
    </RadixPopover.Portal>
  );
}
