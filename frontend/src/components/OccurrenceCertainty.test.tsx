import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { apiMock, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { OccurrenceCertainty, EvidenceForm } from "./OccurrenceCertainty";

type Certainty = components["schemas"]["CertaintyOut"];
const base: Certainty = {
  status: "estimated", amount_estimated: true, date_estimated: false,
  amount: { state: "estimated", value: "1000", source: "history", as_of: "2026-11-01" },
  date: { state: "confirmed", value: "2026-11-20", source: "payroll", as_of: "2026-11-01" },
  original: { amount: "1000", date: "2026-11-20", amount_basis: "last", date_basis: "fixed", as_of: "2026-11-01", backfilled: false },
};

describe("Occurrence certainty", () => {
  it("opens the note someone left, with its provenance, from the keyboard", async () => {
    const noted = { ...base, amount: { ...base.amount, note: "Bill of Nov 1" } };
    const { user } = renderWithProviders(<OccurrenceCertainty value={noted} />);
    await user.click(screen.getByText("Evidence"));
    expect(screen.getByText(/Amount: estimated · history · as of Nov 1, 2026. Bill of Nov 1/)).toBeVisible();
    expect(screen.getByText(/Date: confirmed/)).toBeVisible();
    expect(screen.getByText(/Original estimate/)).toBeVisible();
  });
  // Whether it is an estimate is on the amount itself (#1901).
  it.each(["estimated", "confirmed"] as const)("shows no pill and no words for a plain %s payment", status => {
    const { container } = renderWithProviders(<OccurrenceCertainty value={{ ...base, status, date_estimated: true }} />);
    expect(container).toBeEmptyDOMElement();
  });
  it.each(["pending_review", "matched", "matched_pending"] as const)("distinguishes %s", status => {
    renderWithProviders(<OccurrenceCertainty value={{ ...base, status }} />);
    const label = { pending_review: "Match awaiting review", matched: "Matched actual", matched_pending: "Matched pending bank entry" }[status];
    expect(screen.getByText(label)).toBeInTheDocument();
  });
  it("offers the schedule's answer or Known, never Estimated", () => {
    renderWithProviders(<EvidenceForm transactionId="tx-1" onSaved={() => {}} />);
    const options = [...screen.getByLabelText("Evidence certainty").querySelectorAll("option")].map((o) => o.textContent);
    expect(options).toEqual(["As the schedule says", "Known"]);
  });
  it("sends only the chosen dimension with evidence", async () => {
    mockApi({ "PATCH /schedules/instances/{transaction_id}/certainty": ok(base) });
    const saved = vi.fn();
    const { user } = renderWithProviders(<EvidenceForm transactionId="tx-1" onSaved={saved} />);
    await user.selectOptions(screen.getByLabelText("Evidence dimension"), "date");
    await user.selectOptions(screen.getByLabelText("Evidence certainty"), "confirmed");
    await user.type(screen.getByLabelText("Evidence as of"), "2026-11-15");
    await user.type(screen.getByLabelText("Evidence note"), "Paystub specifies payday");
    await user.click(screen.getByRole("button", { name: "Save evidence" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/instances/{transaction_id}/certainty", {
      params: { path: { transaction_id: "tx-1" } },
      body: { date: { state: "confirmed", source: "user", as_of: "2026-11-15", note: "Paystub specifies payday" } },
    });
    expect(saved).toHaveBeenCalledOnce();
  });
});

it("annotates a projected slot without offering a value edit", async () => {
  mockApi({ "PATCH /schedules/{schedule_id}/occurrences/{occurrence_date}/certainty": ok(base) });
  const saved = vi.fn();
  const slot = { schedule_id: "schedule-1", occurrence_date: "2027-02-01", transaction_id: null, projected: true };
  const { user } = renderWithProviders(<EvidenceForm slot={slot} onSaved={saved} />);
  expect(screen.queryByLabelText("Evidence value")).not.toBeInTheDocument();
  await user.type(screen.getByLabelText("Evidence as of"), "2026-11-15");
  await user.type(screen.getByLabelText("Evidence note"), "Fixed planning estimate for this slot");
  await user.click(screen.getByRole("button", { name: "Save evidence" }));
  expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/{schedule_id}/occurrences/{occurrence_date}/certainty", {
    params: { path: { schedule_id: "schedule-1", occurrence_date: "2027-02-01" } },
    body: { amount: { state: "estimated", source: "user", as_of: "2026-11-15", note: "Fixed planning estimate for this slot" } },
  });
  expect(saved).toHaveBeenCalledOnce();
});

it("explains evidence retained against a previous amount", async () => {
  const { user } = renderWithProviders(<OccurrenceCertainty value={{ ...base, amount: { ...base.amount, note: "Bill of Nov 1", evidence_value: "900" } }} />);
  await user.click(screen.getByText("Evidence"));
  expect(screen.getByText(/Evidence was recorded against \$900.00, not the current amount/)).toBeVisible();
});
