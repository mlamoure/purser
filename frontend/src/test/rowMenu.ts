/* A row's ⋯ menu (components/RowMenu, #1498) in tests. */
import { screen, within } from "@testing-library/react";
import type { UserEvent } from "@testing-library/user-event";

/** The ⋯ button in `scope` (one row, or anything holding one row's menu). */
export const rowMenuButton = (scope: HTMLElement) =>
  within(scope).getByRole("button", { name: /^More actions for / });

/** The items the row's menu offers, in order; the menu is closed again. */
export async function rowMenuItems(user: UserEvent, scope: HTMLElement): Promise<string[]> {
  await user.click(rowMenuButton(scope));
  const items = (await screen.findAllByRole("menuitem")).map((i) => i.textContent ?? "");
  await user.keyboard("{Escape}");
  return items;
}

/** Choose `item` from the row's ⋯ menu. */
export async function rowAction(user: UserEvent, scope: HTMLElement, item: string | RegExp): Promise<void> {
  await user.click(rowMenuButton(scope));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}
