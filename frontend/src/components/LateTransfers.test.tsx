import { screen } from "@testing-library/react";
import { expect, it } from "vitest";
import type { components } from "../api/schema";
import { apiMock, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { LateTransfers } from "./LateTransfers";

const connected: components["schemas"]["LateTransfer"] = {
  id: "tx-1:2", transaction_id: "tx-1", line: 2,
  account_id: "savings", account_name: "Rainy Day Savings", other_account_name: "Everyday Checking",
  direction: "in", amount: "200.00", currency: "USD", date: "2026-12-04", due_on: "2026-12-11",
  payee: "Acme Payroll", headline: "$200.00 hasn't arrived in Rainy Day Savings",
  context_prefix: "From", find_transaction: "split_entry",
};
const manual: typeof connected = {
  ...connected, id: "tx-2", transaction_id: "tx-2", line: null,
  account_id: "stock", account_name: "Stock Plan", find_transaction: null,
  headline: "Did $450.00 arrive in Stock Plan?",
};

it("opens the recorded transfer or account settings and sends the affected account's mark", async () => {
  let list = [connected, manual];
  mockApi({
    "GET /attention/late-transfers": () => ok({ items: list, total: list.length }),
    "PUT /transactions/{tx_id}/cleared": ({ body }) => {
      list = (body as { cleared: boolean }).cleared ? [connected] : [connected, manual];
      return ok();
    },
  });
  const { user } = renderWithProviders(<LateTransfers />);
  expect(await screen.findByRole("link", { name: manual.headline }))
    .toHaveAttribute("href", "/accounts/stock?transaction=tx-2");
  expect(screen.getAllByRole("link", { name: "Transfer settings…" })[1])
    .toHaveAttribute("href", "/accounts/stock?transfer_settings=1");
  expect(screen.getAllByRole("button", { name: "Find transaction" })).toHaveLength(1);
  await user.click(screen.getAllByRole("button", { name: "Mark cleared" })[1]);
  expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
    params: { path: { tx_id: "tx-2" } }, body: { account: "stock", cleared: true },
  });
  expect(await screen.findByRole("status")).toHaveTextContent("Marked cleared in Stock Plan");
  expect(screen.queryByRole("link", { name: manual.headline })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Undo" }));
  expect(await screen.findByRole("link", { name: manual.headline })).toBeInTheDocument();
});

it("opens the existing split matching panel with the affected account", async () => {
  mockApi({
    "GET /attention/late-transfers": ok({ items: [connected], total: 1 }),
    "GET /merges": ok([]),
  });
  const { user } = renderWithProviders(<LateTransfers />);
  await user.click(await screen.findByRole("button", { name: "Find transaction" }));
  expect(await screen.findByRole("heading", { name: "Match split entries" })).toBeInTheDocument();
  expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "savings" } } });
});
