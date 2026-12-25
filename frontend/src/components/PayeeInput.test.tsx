import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok, type CallInit, type Reply } from "../test/api";
import { renderWithProviders } from "../test/render";
import { PayeeInput } from "./PayeeInput";

type PayeeOut = components["schemas"]["PayeeOut"];

const payeeOut = (payee: string, over: Partial<PayeeOut> = {}): PayeeOut => ({
  payee, count: 3, last_used: "2026-11-02", category: null, ...over,
});
const CAFE = payeeOut("Corner Cafe", { category: "expenses.dining" });
const BOOKS = payeeOut("Corner Books");

function Form({ onChoose, onSubmit = () => {}, initial = "", account }: {
  onChoose?: (payee: PayeeOut) => void; onSubmit?: () => void; initial?: string; account?: string;
}) {
  const [value, setValue] = useState(initial);
  return (
    <form onSubmit={(e) => { e.preventDefault(); onSubmit(); }}>
      <label>
        Payee
        <PayeeInput value={value} account={account} onChange={setValue} onChoose={onChoose} />
      </label>
      <label>Memo<input /></label>
      <button type="submit">Save</button>
    </form>
  );
}

const field = () => screen.getByRole("combobox", { name: "Payee" });
const names = () => within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent);
const asked = () => apiMock.GET.mock.calls.filter(([path]) => path === "/payees").map(([, init]) => (init as CallInit).params?.query);

describe("PayeeInput", () => {
  it("lists the payees for what is typed, asked once after a pause, with the account", async () => {
    mockApi({ "GET /payees": ok({ items: [CAFE, BOOKS] }) });
    const { user } = renderWithProviders(<Form account="assets.checking" />);
    expect(field()).toHaveAttribute("aria-expanded", "false");
    await user.type(field(), "corner");
    await screen.findByRole("listbox", { name: "Payees" });
    expect(names()).toEqual(["Corner Cafe", "Corner Books"]);
    expect(asked()).toEqual([{ q: "corner", limit: 8, account: "assets.checking" }]);
    expect(field()).toHaveAttribute("aria-expanded", "true");
    expect(field()).toHaveAttribute("aria-controls", screen.getByRole("listbox").id);
    // The list never becomes part of the field's own name.
    expect(field()).toHaveAccessibleName("Payee");
  });

  it("asks nothing for a payee already there, or once the field is emptied", async () => {
    const { user } = renderWithProviders(<Form initial="Corner Cafe" />);
    await user.click(field());
    await user.clear(field());
    await act(() => new Promise((resolve) => setTimeout(resolve, 200)));
    expect(asked()).toEqual([]);
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("ignores the answer to an older text", async () => {
    let answerOld: (reply: Reply) => void = () => {};
    mockApi({
      "GET /payees": (init) =>
        init.params?.query?.q === "co"
          ? new Promise<Reply>((resolve) => { answerOld = resolve; })
          : ok({ items: [CAFE] }),
    });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), "co");
    await waitFor(() => expect(asked()).toHaveLength(1));
    await user.type(field(), "rner c");
    await screen.findByRole("option", { name: "Corner Cafe" });
    await act(async () => answerOld(ok({ items: [BOOKS] })));
    expect(names()).toEqual(["Corner Cafe"]);
  });

  it("moves with Down and Up, and Enter chooses without sending the form", async () => {
    mockApi({ "GET /payees": ok({ items: [CAFE, BOOKS] }) });
    const onChoose = vi.fn();
    const onSubmit = vi.fn();
    const { user } = renderWithProviders(<Form onChoose={onChoose} onSubmit={onSubmit} />);
    await user.type(field(), "cor");
    await screen.findByRole("listbox");
    expect(field()).not.toHaveAttribute("aria-activedescendant");
    await user.keyboard("{ArrowDown}{ArrowDown}{ArrowUp}");
    const cafe = screen.getByRole("option", { name: "Corner Cafe" });
    expect(cafe).toHaveAttribute("aria-selected", "true");
    expect(field()).toHaveAttribute("aria-activedescendant", cafe.id);
    expect(field()).toHaveValue("cor");
    await user.keyboard("{Enter}");
    expect(field()).toHaveValue("Corner Cafe");
    expect(onChoose).toHaveBeenCalledExactlyOnceWith(CAFE);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("Enter with no payee picked sends the form with the text typed", async () => {
    mockApi({ "GET /payees": ok({ items: [CAFE] }) });
    const onSubmit = vi.fn();
    const { user } = renderWithProviders(<Form onSubmit={onSubmit} />);
    await user.type(field(), "Corner");
    await screen.findByRole("listbox");
    await user.keyboard("{Enter}");
    expect(onSubmit).toHaveBeenCalledOnce();
    expect(field()).toHaveValue("Corner");
  });

  it("chooses on a click and keeps the focus in the field", async () => {
    mockApi({ "GET /payees": ok({ items: [CAFE, BOOKS] }) });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), "cor");
    await user.click(await screen.findByRole("option", { name: "Corner Books" }));
    expect(field()).toHaveValue("Corner Books");
    expect(field()).toHaveFocus();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("Escape closes the list and keeps the text; Down opens it again", async () => {
    mockApi({ "GET /payees": ok({ items: [CAFE] }) });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), "cor");
    await screen.findByRole("listbox");
    await user.keyboard("{ArrowDown}{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(field()).toHaveValue("cor");
    expect(field()).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(await screen.findByRole("listbox")).toBeInTheDocument();
  });

  it("Tab leaves with the text typed, or with the payee moved to", async () => {
    mockApi({ "GET /payees": ok({ items: [CAFE] }) });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), "cor");
    await screen.findByRole("listbox");
    await user.tab();
    expect(field()).toHaveValue("cor");
    expect(screen.getByLabelText("Memo")).toHaveFocus();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    await user.type(field(), "n");
    await screen.findByRole("listbox");
    await user.keyboard("{ArrowDown}");
    await user.tab();
    expect(field()).toHaveValue("Corner Cafe");
    expect(screen.getByLabelText("Memo")).toHaveFocus();
  });

  it("shows no list when the payees cannot be read", async () => {
    mockApi({ "GET /payees": fail(500, "no") });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), "cor");
    await waitFor(() => expect(asked()).toHaveLength(1));
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(field()).toHaveValue("cor");
  });
});
