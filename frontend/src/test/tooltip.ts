import { act, fireEvent, waitFor } from "@testing-library/react";

/** The open tooltip's element (chip or card), or null (components/Tooltip.tsx). */
export const openTip = () => document.querySelector<HTMLElement>("[data-radix-popper-content-wrapper] > *");

async function opened(): Promise<HTMLElement> {
  return waitFor(() => {
    const tip = openTip();
    if (!tip) throw new Error("no tooltip is open");
    return tip;
  });
}

/** Rest a mouse pointer on `el`; resolves to its tooltip once it opens. */
export function hoverTip(el: Element): Promise<HTMLElement> {
  fireEvent.pointerMove(el, { pointerType: "mouse" });
  return opened();
}

/** Focus `el`, as Tab would (afresh if it has focus already); resolves to
 * its tooltip once it opens. */
export function focusTip(el: HTMLElement): Promise<HTMLElement> {
  act(() => {
    el.blur();
    el.focus();
  });
  return opened();
}

/** Close the open tooltip with Escape and wait until it is gone. */
export async function closeTip(): Promise<void> {
  fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
  await waitFor(() => {
    if (openTip()) throw new Error("a tooltip is still open");
  });
}
