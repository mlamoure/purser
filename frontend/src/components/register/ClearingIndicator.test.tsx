import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { ClearingIndicator } from "./ClearingIndicator";

type TransactionOut = components["schemas"]["TransactionOut"];

const row = (over: Partial<TransactionOut>): TransactionOut =>
  ({
    id: "tx-1",
    date: "2026-11-12",
    status: "posted",
    clearing_status: "not_cleared",
    clearing_date: "2026-11-12",
    clearing_marked: false,
    ...over,
  }) as TransactionOut;

const PUT = "PUT /transactions/{tx_id}/cleared";

describe("ClearingIndicator (#1455)", () => {
  it("marks a posted row the bank has not sent cleared, on the register's account", async () => {
    mockApi({ [PUT]: ok({}) });
    renderWithProviders(<ClearingIndicator t={row({})} accountId="acct-1" />);
    await userEvent.click(screen.getByRole("button", { name: /^Not cleared:.*Mark it cleared$/ }));
    expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
      params: { path: { tx_id: "tx-1" } },
      body: { cleared: true, account: "acct-1" },
    });
  });

  it("takes a person's mark away, from a list across accounts", async () => {
    mockApi({ [PUT]: ok({}) });
    renderWithProviders(<ClearingIndicator t={row({ clearing_status: "cleared", clearing_marked: true })} />);
    const button = screen.getByRole("button", { name: /^Cleared: marked cleared on .*Mark it not cleared$/ });
    expect(button).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(button);
    expect(apiMock.PUT).toHaveBeenCalledWith("/transactions/{tx_id}/cleared", {
      params: { path: { tx_id: "tx-1" } },
      body: { cleared: false },
    });
  });

  it.each([
    ["the bank's check", { clearing_status: "cleared" as const }],
    ["a bank pending", { clearing_status: "pending" as const }],
    ["a pending row", { status: "pending" as const }],
    ["a waiting manual transaction", { unmatched: "hand_entry" as const }],
  ])("is no button for %s", (_name, over) => {
    renderWithProviders(<ClearingIndicator t={row(over)} />);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.getByRole("img")).toBeInTheDocument();
  });

  it("shows the server's reason when the mark is refused", async () => {
    mockApi({ [PUT]: fail(422, "this side has no clearing mark to change") });
    renderWithProviders(<ClearingIndicator t={row({})} />);
    await userEvent.click(screen.getByRole("button"));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("no clearing mark"));
  });
});
