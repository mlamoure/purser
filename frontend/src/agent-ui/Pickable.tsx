import { Slot } from "@radix-ui/react-slot";
import { useCallback, useRef, type ReactElement } from "react";
import type { PickableElement, PickedItem } from "./types";

const pickables = new WeakMap<PickableElement, PickedItem>();
export const PICKABLE = "[data-agent-pickable]";

export function pickedItem(element: PickableElement): PickedItem | undefined {
  return pickables.get(element);
}

/** Keeps the original DOM node (in particular a table row or an SVG bar). */
export function usePickable<Element extends PickableElement>(
  anchor: PickedItem["anchor"] | undefined,
  label: string,
  { resolve, identity, questions }: Pick<PickedItem, "resolve" | "identity" | "questions"> = {},
) {
  const element = useRef<Element | null>(null);
  const ref = useCallback((node: Element | null) => {
    if (element.current) pickables.delete(element.current);
    element.current = node;
    if (node && anchor) pickables.set(node, { anchor, label, element: node, resolve, identity, questions });
  }, [anchor, label, resolve, identity, questions]);

  return { element, props: { ref, "data-agent-pickable": anchor?.kind } };
}

export function Pickable({
  anchor,
  label,
  resolve,
  identity,
  questions,
  children,
}: Omit<PickedItem, "anchor"> & {
  /** Undefined until the item's read has answered: nothing to pick yet. */
  anchor: PickedItem["anchor"] | undefined;
  children: ReactElement;
}) {
  const { props } = usePickable<HTMLElement>(anchor, label, { resolve, identity, questions });
  return <Slot {...props}>{children}</Slot>;
}
