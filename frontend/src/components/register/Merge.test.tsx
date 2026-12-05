/** Split entries and merges (#1042): the merge panel's preview and merge,
 * and Needs attention's item per account with Merge and Keep. */
import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { mergeOut, splitEntriesOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { hoverTip } from "../../test/tooltip";
import { MergePanel, SplitEntriesList, coversText } from "./Merge";

const entry = (name: RegExp) => screen.getByRole("checkbox", { name });

describe("MergePanel (#1042)", () => {
  it("lists both sides unpaired, totals the ticked ones, previews, then merges", async () => {
    mockApi({
      "GET /merges": ok([splitEntriesOut()]),
      "POST /merges": (init) => ok(mergeOut({ dry_run: (init.body as { dry_run: boolean }).dry_run })),
    });
    const onDone = vi.fn();
    const { user } = renderWithProviders(<MergePanel account="acct-401k" onClose={vi.fn()} onDone={onDone} />);

    expect(await screen.findByRole("heading", { name: "Merge split entries on Example 401(k)" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } });
    expect(screen.getByRole("group", { name: "Split entries waiting for a bank row" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Bank rows on this account" })).toBeInTheDocument();
    // Nothing is ticked for the person, and nothing can be previewed yet.
    expect(screen.getAllByRole("checkbox").every((c) => !(c as HTMLInputElement).checked)).toBe(true);
    // Switched off, Preview says why on hover (#1114), and a click sends nothing.
    const preview = screen.getByRole("button", { name: "Preview" });
    expect(preview).toHaveAttribute("aria-disabled", "true");
    expect(await hoverTip(preview)).toHaveTextContent("Tick at least one split entry and one bank row");
    await user.click(preview);
    expect(apiMock.POST).not.toHaveBeenCalled();

    await user.click(entry(/EXAMPLE PAYROLL/));
    await user.click(entry(/EXAMPLE PLAN CONTRIBUTION/));
    expect(screen.getByText(/Difference \$200\.00/)).toBeInTheDocument();
    await user.click(entry(/EXAMPLE BONUS/));
    expect(screen.getByText(/Split entries \$600\.00 · Bank rows \$600\.00 · The two sides agree\./)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Merge" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Preview" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/merges", {
      body: {
        entries: [
          { transaction_id: "tx-pay-1", line: 1 },
          { transaction_id: "tx-bonus-1", line: 2 },
        ],
        row_ids: ["row-401k-1"],
        account: "acct-401k",
        dry_run: true,
      },
    });
    expect(await screen.findByText(/Merging makes the bank row the record on this account, Nov 16, 2026, \$600\.00, covering 2 split entries\./)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Merge" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(apiMock.POST).toHaveBeenLastCalledWith("/merges", {
      body: expect.objectContaining({ row_ids: ["row-401k-1"], dry_run: false }),
    });
  });

  it("shows the server's refusal, and a preview stands only for its selection", async () => {
    mockApi({
      "GET /merges": ok([splitEntriesOut()]),
      "POST /merges": fail(422, "the entries total 400.00 and the rows 600.00: they must be equal"),
    });
    const { user } = renderWithProviders(<MergePanel account="acct-401k" onClose={vi.fn()} />);
    await user.click(await screen.findByRole("checkbox", { name: /EXAMPLE PAYROLL/ }));
    await user.click(entry(/EXAMPLE PLAN CONTRIBUTION/));
    await user.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("they must be equal");
    expect(screen.queryByRole("button", { name: "Merge" })).not.toBeInTheDocument();

    mockApi({ "POST /merges": ok(mergeOut()) });
    await user.click(entry(/EXAMPLE BONUS/));
    await user.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByRole("button", { name: "Merge" })).toBeInTheDocument();
    // Changing what is ticked takes the preview (and Merge) away.
    await user.click(entry(/EXAMPLE BONUS/));
    expect(screen.queryByRole("button", { name: "Merge" })).not.toBeInTheDocument();
  });

  it("says so when nothing waits on the account", async () => {
    mockApi({ "GET /merges": ok([]) });
    renderWithProviders(<MergePanel account="acct-401k" onClose={vi.fn()} />);
    expect(await screen.findByText("No split entry is waiting for a bank row on this account.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Preview" })).not.toBeInTheDocument();
  });
});

describe("SplitEntriesList (Needs attention, #1042)", () => {
  it("lists an account's entries and rows unpaired, and Merge opens the merge panel for it", async () => {
    mockApi({ "GET /merges": ok([splitEntriesOut()]) });
    const { user } = renderWithProviders(<SplitEntriesList groups={[splitEntriesOut()]} focus={null} />);
    const item = screen.getAllByRole("listitem")[0];
    expect(within(item).getByText("Example 401(k)")).toBeInTheDocument();
    expect(screen.getByText("Split entries waiting for a bank row")).toBeInTheDocument();
    expect(screen.getByText("Bank rows that could settle them")).toBeInTheDocument();
    expect(screen.getByText("EXAMPLE PAYROLL")).toBeInTheDocument();
    expect(screen.getByText("EXAMPLE PLAN CONTRIBUTION")).toBeInTheDocument();
    // No entry has waited long: no Keep.
    expect(screen.queryByRole("button", { name: /^Keep/ })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Merge: Example 401(k)" }));
    expect(await screen.findByRole("heading", { name: "Merge split entries on Example 401(k)" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } });
  });

  it("offers Keep for the long-waiting entries only, behind a confirm", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const base = splitEntriesOut();
    const group = splitEntriesOut({
      rows: [],
      entries: [{ ...base.entries[0], waiting_days: 30, long_waiting: true }, base.entries[1]],
    });
    mockApi({ "POST /merges/keep": ok(mergeOut({ kind: "kept", dry_run: false, rows: [], entries: [base.entries[0]] })) });
    const { user } = renderWithProviders(<SplitEntriesList groups={[group]} focus={null} />);
    expect(screen.getByText("waiting long")).toBeInTheDocument();
    expect(screen.getByText("None yet.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Keep: Example 401(k)" }));
    expect(confirm).toHaveBeenCalled();
    expect(apiMock.POST).toHaveBeenCalledWith("/merges/keep", {
      body: { entries: [{ transaction_id: "tx-pay-1", line: 1 }], dry_run: false },
    });
    expect(await screen.findByText("Kept 1 split entry.")).toBeInTheDocument();
    confirm.mockRestore();
  });

  it("keeps nothing when the person cancels", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const base = splitEntriesOut();
    const group = splitEntriesOut({ entries: [{ ...base.entries[0], long_waiting: true }] });
    const { user } = renderWithProviders(<SplitEntriesList groups={[group]} focus={null} />);
    await user.click(screen.getByRole("button", { name: "Keep: Example 401(k)" }));
    expect(apiMock.POST).not.toHaveBeenCalled();
    confirm.mockRestore();
  });
});

describe("coversText (#1042)", () => {
  it("names each covered entry by payee, date and amount", () => {
    expect(
      coversText({
        merge_id: "m-1",
        automatic: false,
        covers: [
          { transaction_id: "tx-pay-1", line: 1, date: "2026-11-14", payee: "EXAMPLE PAYROLL", amount: "400.0000" },
          { transaction_id: "tx-bonus-1", line: 2, date: "2026-11-14", payee: null, memo: "Bonus", amount: "200.0000" },
        ],
      }),
    ).toBe("EXAMPLE PAYROLL Nov 14, 2026 $400.00 + Bonus Nov 14, 2026 $200.00");
  });
});
