/** Split entries and merges (#1042): the merge panel's preview and merge,
 * Needs attention's supported combinations with their evidence and Review
 * (#1186), and the register's account reconciliation with Keep. */
import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { combinationOut, linkPreview, mergeOut, splitEntriesOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { hoverTip } from "../../test/tooltip";
import { AccountReconciliation, MergePanel, SplitEntriesList, coversText, daysFromRow, listedForAttention } from "./Merge";

const entry = (name: RegExp) => screen.getByRole("checkbox", { name });

describe("MergePanel (#1042)", () => {
  it("lists both sides unpaired, totals the ticked ones, previews, then merges", async () => {
    mockApi({
      "GET /merges": ok([splitEntriesOut()]),
      "POST /merges": (init) => ok(mergeOut({ dry_run: (init.body as { dry_run: boolean }).dry_run })),
      "POST /matching/link-preview": ok(linkPreview()),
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

    // The difference is the ticked rows' total less the ticked entries', live.
    await user.click(entry(/EXAMPLE PAYROLL/));
    expect(screen.getByText(/Split entries \$400\.00 · Bank rows \$0\.00 · Difference -\$400\.00/)).toBeInTheDocument();
    await user.click(entry(/EXAMPLE PLAN CONTRIBUTION/));
    expect(screen.getByText(/Difference \$200\.00/)).toBeInTheDocument();
    await user.click(entry(/EXAMPLE BONUS/));
    expect(
      screen.getByText(/Split entries \$600\.00 · Bank rows \$600\.00 · Difference \$0\.00 · The two sides agree\./),
    ).toBeInTheDocument();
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

    // Two entries for one row: no rule is offered (decision 241).
    expect(screen.queryByRole("checkbox", { name: /Link these automatically/ })).not.toBeInTheDocument();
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
      "POST /matching/link-preview": ok(linkPreview()),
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

  it("offers the link's rule for one entry and one row (decision 241)", async () => {
    mockApi({
      "GET /merges": ok([splitEntriesOut()]),
      "POST /merges": (init) => ok(mergeOut({ dry_run: (init.body as { dry_run: boolean }).dry_run })),
      "POST /matching/link-preview": ok(linkPreview({ repeats: true, reason: { linked_before: 1, would_link: 0 } })),
    });
    const { user } = renderWithProviders(<MergePanel account="acct-401k" onClose={vi.fn()} />);
    await user.click(await screen.findByRole("checkbox", { name: /EXAMPLE PAYROLL/ }));
    await user.click(entry(/EXAMPLE PLAN CONTRIBUTION/));
    await user.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByRole("checkbox", { name: /Link these automatically from now on/ })).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Merge" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenLastCalledWith("/merges", {
        body: expect.objectContaining({ dry_run: false, create_rule: true, link_earlier: false }),
      }),
    );
  });

  it("says so when nothing waits on the account", async () => {
    mockApi({ "GET /merges": ok([]) });
    renderWithProviders(<MergePanel account="acct-401k" onClose={vi.fn()} />);
    expect(await screen.findByText("No split entry is waiting for a bank row on this account.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Preview" })).not.toBeInTheDocument();
  });
});

/** The fixture's two entries and its bank row as one supported combination,
 * with a third entry that belongs to none. */
const combined = () =>
  splitEntriesOut({
    entries: [
      ...splitEntriesOut().entries,
      { transaction_id: "tx-other", line: 1, date: "2026-11-15", payee: "EXAMPLE EXPENSES", memo: null, amount: "75.0000", waiting_days: 2, no_counterpart: false },
    ],
    combinations: [combinationOut()],
  });

describe("SplitEntriesList (Needs attention, #1042, #1186)", () => {
  it("lists an account only for a supported combination or a merge the bank took back", () => {
    const waitingOnly = splitEntriesOut({ account_id: "acct-quiet" });
    const undone = splitEntriesOut({
      account_id: "acct-undone",
      undone: [{ merge_id: "m-9", at: "2026-11-16T08:00:00Z", reason: "pending_changed" }],
    });
    expect(listedForAttention([waitingOnly, combined(), undone]).map((g) => g.account_id)).toEqual([
      "acct-401k",
      "acct-undone",
    ]);
  });

  it("shows a combination's evidence: the row, the entries with their days from it, the total and the difference", () => {
    mockApi({});
    renderWithProviders(<SplitEntriesList groups={[combined()]} focus={null} />);
    const item = within(screen.getByRole("list", { name: "Combined matches on Example 401(k)" })).getAllByRole("listitem")[0];
    expect(within(item).getByText("Bank row").parentElement).toHaveTextContent(
      "Nov 16, 2026EXAMPLE PLAN CONTRIBUTION$600.00posted",
    );
    const entries = within(within(item).getByRole("list")).getAllByRole("listitem");
    expect(entries.map((e) => e.textContent)).toEqual([
      "Nov 14, 2026EXAMPLE PAYROLL$400.002 days before the row",
      "Nov 17, 2026Bonus$200.001 day after the row",
    ]);
    expect(item).toHaveTextContent("Entries total $600.00 · Difference from the row $0.00");
    expect(within(item).getByText("same payee")).toBeInTheDocument();
    // An entry outside the combination is not evidence, and nothing here keeps one.
    expect(screen.queryByText("EXAMPLE EXPENSES")).not.toBeInTheDocument();
    expect(screen.queryByText("waiting long")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Keep/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Merge/ })).not.toBeInTheDocument();
    // Nothing was read or written to show it.
    expect(apiMock.GET).not.toHaveBeenCalled();
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("does not say same payee when the entries' splits name different payees", () => {
    const group = splitEntriesOut({ combinations: [combinationOut({ same_payee: false })] });
    renderWithProviders(<SplitEntriesList groups={[group]} focus={null} />);
    expect(screen.queryByText("same payee")).not.toBeInTheDocument();
  });

  it("Review opens the merge with exactly that row and those entries ticked, and merges only on Merge", async () => {
    mockApi({
      "GET /merges": ok([combined()]),
      "POST /merges": (init) => ok(mergeOut({ dry_run: (init.body as { dry_run: boolean }).dry_run })),
      "POST /matching/link-preview": ok(linkPreview()),
    });
    const { user } = renderWithProviders(<SplitEntriesList groups={[combined()]} focus={null} />);
    await user.click(screen.getByRole("button", { name: "Review: Example 401(k), Nov 16, 2026 $600.00" }));
    expect(await screen.findByRole("heading", { name: "Merge split entries on Example 401(k)" })).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/merges", { params: { query: { account: "acct-401k" } } });
    // The panel lists every waiting entry and row; only the combination's are ticked.
    expect(await screen.findByRole("checkbox", { name: /EXAMPLE PAYROLL/ })).toBeChecked();
    expect(entry(/EXAMPLE BONUS/)).toBeChecked();
    expect(entry(/EXAMPLE PLAN CONTRIBUTION/)).toBeChecked();
    expect(entry(/EXAMPLE EXPENSES/)).not.toBeChecked();
    expect(
      screen.getByText(/Split entries \$600\.00 · Bank rows \$600\.00 · Difference \$0\.00 · The two sides agree\./),
    ).toBeInTheDocument();
    // Opening the review wrote nothing.
    expect(apiMock.POST).not.toHaveBeenCalled();

    // The difference follows what is ticked.
    await user.click(entry(/EXAMPLE EXPENSES/));
    expect(screen.getByText(/Split entries \$675\.00 · Bank rows \$600\.00 · Difference -\$75\.00/)).toBeInTheDocument();
    await user.click(entry(/EXAMPLE EXPENSES/));

    // Merge is there only after the server's own check of this selection.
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
    await user.click(await screen.findByRole("button", { name: "Merge" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenLastCalledWith("/merges", {
        body: expect.objectContaining({ row_ids: ["row-401k-1"], dry_run: false }),
      }),
    );
    expect(await screen.findByText("Merged 2 split entries.")).toBeInTheDocument();
  });

  it("says when the bank's change undid a merge, with the way to the account's register", () => {
    const group = splitEntriesOut({ undone: [{ merge_id: "m-9", at: "2026-11-16T08:00:00Z", reason: "pending_changed" }] });
    renderWithProviders(<SplitEntriesList groups={[group]} focus={null} />);
    expect(screen.getByText(/which undid 1 merge this week/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "merge them in the account's register" })).toHaveAttribute(
      "href",
      "/accounts/acct-401k?status=unmatched",
    );
    expect(screen.queryByRole("button", { name: /^Review/ })).not.toBeInTheDocument();
  });

  it("words the days from the row", () => {
    expect(daysFromRow(0)).toBe("the same day as the row");
    expect(daysFromRow(-1)).toBe("1 day before the row");
    expect(daysFromRow(3)).toBe("3 days after the row");
  });
});

describe("AccountReconciliation (#1186, decision 228)", () => {
  const old = { transaction_id: "tx-old", line: 2, date: "2026-08-14", payee: null, memo: "Summer bonus", amount: "400.0000", waiting_days: 95, no_counterpart: true };

  it("renders nothing when the server flags no entry", () => {
    mockApi({});
    const { container } = renderWithProviders(<AccountReconciliation group={splitEntriesOut()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("names an entry with no payee by its memo, and shows the server's refusal of a Keep", async () => {
    mockApi({ "POST /merges/keep": fail(422, "the entry is no longer waiting") });
    const { user } = renderWithProviders(
      <AccountReconciliation group={splitEntriesOut({ entries: [old], reconcile_count: 1 })} currency="USD" />,
    );
    const block = screen.getByRole("region", { name: "Account reconciliation" });
    expect(within(block).getByRole("listitem")).toHaveTextContent("Aug 14, 2026Summer bonus$400.00");
    await user.click(within(block).getByRole("button", { name: "Keep Summer bonus, Aug 14, 2026" }));
    expect(await within(block).findByRole("alert")).toHaveTextContent("the entry is no longer waiting");
    expect(within(block).queryByRole("status")).not.toBeInTheDocument();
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
