import { screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { TransferSettings } from "./TransferSettings";

const setting: components["schemas"]["TransferAlert"] = {
  days: 7, is_default: true,
  choices: ([3, 7, 14, 30, 0] as const).map((days) => ({
    days, label: days ? `${days} days` : "Never", is_default: days === 7,
  })),
};

it("draws the effective value and default from the server and saves only an explicit choice", async () => {
  const close = vi.fn();
  mockApi({ "PATCH /accounts/{account_id}": ok() });
  const { user } = renderWithProviders(<TransferSettings accountId="savings" setting={setting} onClose={close} />);
  const choice = screen.getByRole("combobox", { name: "Tell me if a transfer hasn't arrived after" });
  expect(choice).toHaveValue("7");
  expect(screen.getByRole("option", { name: "7 days (default)" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(apiMock.PATCH).not.toHaveBeenCalled();
  await user.selectOptions(choice, "0");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(apiMock.PATCH).toHaveBeenCalledWith("/accounts/{account_id}", {
    params: { path: { account_id: "savings" } }, body: { transfer_alert_days: 0 },
  });
});
