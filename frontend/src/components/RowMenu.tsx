/* A row's own actions in one "⋯" menu at the row's end (#1498, decision
 * 418), the register's pattern (RegisterRow.tsx) for every list: the button
 * is named "More actions for <row>", a destructive item keeps its
 * confirmation and sits after a separator in the destructive style, and a
 * hint that sat on a button sits beside its item. A choice that opens a form
 * under or in the row lets the form take focus (`opensForm`, and the form's
 * first control takes `ref={focusSoon}`); when the form closes,
 * `useFocusOnClose` hands focus back to the ⋯ button. */

import { Fragment, forwardRef, useEffect, useRef, type RefObject } from "react";
import { MoreHorizontal } from "lucide-react";
import { Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger } from "./Menu";
import { Hint } from "./Tooltip";
import { Button } from "./ui";

export type RowAction = {
  key: string;
  label: string;
  onSelect: () => void;
  /** One short sentence beside the item (decision 210). */
  hint?: string;
  destructive?: boolean;
  disabled?: boolean;
  /** The item opens a form that takes focus: the menu does not hand focus
   * back to its button as it closes. */
  opensForm?: boolean;
};

/** The ⋯ button and its menu. Nothing renders when there is no action. */
export const RowMenu = forwardRef<HTMLButtonElement, { name: string; actions: RowAction[] }>(function RowMenu(
  { name, actions },
  ref,
) {
  const openingForm = useRef(false);
  if (actions.length === 0) return null;
  return (
    <Menu>
      <MenuTrigger asChild>
        <Button
          ref={ref}
          size="sm"
          variant="ghost"
          className="h-8 w-8 shrink-0 px-0 text-muted-foreground"
          aria-label={`More actions for ${name}`}
        >
          <MoreHorizontal aria-hidden="true" className="h-4 w-4" />
        </Button>
      </MenuTrigger>
      <MenuContent
        onCloseAutoFocus={(event) => {
          if (openingForm.current) event.preventDefault();
          openingForm.current = false;
        }}
      >
        {actions.map((a, i) => {
          const item = (
            <MenuItem
              destructive={a.destructive}
              disabled={a.disabled}
              onSelect={() => {
                openingForm.current = !!a.opensForm;
                a.onSelect();
              }}
            >
              {a.label}
            </MenuItem>
          );
          return (
            <Fragment key={a.key}>
              {a.destructive && i > 0 && !actions[i - 1].destructive && <MenuSeparator />}
              {a.hint ? (
                // Beside the item, so it never covers the next one.
                <Hint side="left" text={a.hint}>
                  {item}
                </Hint>
              ) : (
                item
              )}
            </Fragment>
          );
        })}
      </MenuContent>
    </Menu>
  );
});

/** A ref for the ⋯ button that takes focus back when `open` (a form the menu
 * opened) turns false. */
export function useFocusOnClose(open: boolean): RefObject<HTMLButtonElement | null> {
  const ref = useRef<HTMLButtonElement>(null);
  const was = useRef(open);
  useEffect(() => {
    if (was.current && !open) ref.current?.focus();
    was.current = open;
  }, [open]);
  return ref;
}

/** A callback ref for a form's first control when a ⋯ menu opens the form:
 * it takes focus once the menu has closed (the menu keeps focus inside it
 * until then, so `autoFocus` would lose it). Module-level, so React calls it
 * only when the control mounts. */
export function focusSoon(el: HTMLElement | null): void {
  if (el) setTimeout(() => el.focus());
}
