import { act, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok, type Reply } from "../test/api";
import {
  accountOut,
  linkPreview,
  matchSuggestion,
  ruleOut,
  splitBackingSuggestion,
  splitSuggestion,
  transferLinkSuggestion,
  transferPairSuggestion,
} from "../test/fixtures";
import { shownText, spokenText } from "../test/a11y";
import { renderWithProviders } from "../test/render";
import { closeTip, focusTip } from "../test/tooltip";
import {
  confirmableInBulk,
  matchBadges,
  matchCompared,
  matchDifference,
  SuggestionCard,
  type SuggestionOut,
} from "./SuggestionCard";

const DECIDE = "POST /suggestions/{suggestion_id}/decide";
const SET_STATE = "POST /rules/{rule_id}/state";
const PREVIEW = "POST /matching/link-preview";

/** The accounts the cards' drafts name by path: each card reads them by name
 * (#552, the #541 helpers over GET /accounts). */
const ACCOUNTS = [
  accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
  accountOut({ id: "a-2", name: "Rainy Day Savings", path: "assets.savings" }),
  accountOut({ id: "a-3", name: "Example Card", path: "liabilities.card", type: "credit_card" }),
  accountOut({ id: "a-4", name: "Example Brokerage", path: "assets.broker", type: "brokerage" }),
  accountOut({ id: "a-5", name: "Example 401(k)", path: "assets.retirement", type: "brokerage" }),
];
beforeEach(() => mockApi({ "GET /accounts": ok(ACCOUNTS), "GET /matching/proposed": ok([]) }));

describe("SuggestionCard — proposed schedule change", () => {
  const suggestion = transferLinkSuggestion({
    id: "change-1",
    kind: "schedule_update",
    source: "agent",
    headline: "Proposed schedule change for Example Supply",
    draft: {
      schedule_id: "schedule-1",
      current: { amount: "-43.0000", match_days: 3, timing_varies: false },
      proposed: { amount: "-48.0000", match_days: 5, timing_varies: true },
    },
    evidence_summary: { note: "The order confirmation changed the delivery date." },
  });

  it.each([
    ["Apply changes", "accept"], ["Snooze 30d", "snooze"], ["Reject", "reject"],
  ])("shows the exact proposal and sends %s", async (button, decision) => {
    mockApi({
      "GET /categories": ok([]),
      [DECIDE]: ok({ suggestion, schedule: null, rule: null }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={suggestion} />);
    expect(screen.getByRole("link", { name: suggestion.headline })).toHaveAttribute(
      "href", "/schedules?schedule=schedule-1",
    );
    expect(screen.getByRole("columnheader", { name: "Current" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Proposed" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "Amount -$43.00 -$48.00" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "Days from expected date 3 5" })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: "Timing varies No Yes" })).toBeInTheDocument();
    expect(screen.getByText("The order confirmation changed the delivery date.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: button }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "change-1" } },
      body: { decision, reject_scope: "exact" },
    });
  });

  it("shows the reason when a newer edit withdrew the change", async () => {
    mockApi({
      "GET /categories": ok([]),
      [DECIDE]: fail(422, "schedule_change_withdrawn: The schedule changed. Review the current schedule."),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={suggestion} />);
    await user.click(screen.getByRole("button", { name: "Apply changes" }));
    expect(await screen.findByText("The schedule changed. Review the current schedule.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply changes" })).toBeDisabled();
  });

  it("says in words what a changed difference rule does", () => {
    mockApi({ "GET /categories": ok([]) });
    renderWithProviders(<SuggestionCard suggestion={{
      ...suggestion,
      draft: {
        schedule_id: "schedule-1",
        current: { on_difference: "line" }, proposed: { on_difference: "uncategorized" },
      },
    }} />);
    expect(screen.getByRole("row", {
      name: "When the amount differs Add to a split line Leave it uncategorized",
    })).toBeInTheDocument();
  });

  it("names the tags a change puts on the schedule and its lines (#1728)", () => {
    mockApi({ "GET /categories": ok([]) });
    const line = (tags: string[]) => [{ category: null, amount: "-20.0000", ...(tags.length ? { tags } : {}) }];
    renderWithProviders(<SuggestionCard suggestion={{
      ...suggestion,
      draft: {
        schedule_id: "schedule-1",
        current: { tags: [], lines: line([]) },
        proposed: { tags: ["Lake house", "Work"], lines: line(["Gift"]) },
      },
    }} />);
    expect(screen.getAllByRole("row").slice(1).map((row) => row.textContent)).toEqual([
      "TagsNoneLake house, Work",
      "Split linesNone · -$20.00None · -$20.00 · tag Gift",
    ]);
  });

  it("shows a changed amount as the two choices, without the settings behind them (#1900)", () => {
    mockApi({ "GET /categories": ok([]) });
    renderWithProviders(<SuggestionCard suggestion={{
      ...suggestion,
      draft: {
        schedule_id: "schedule-1",
        current: { payment_amount: "minimum_due", later_window: 6, amount_from: "minimum_due", estimate_count: 6 },
        proposed: { payment_amount: "statement_balance", later_window: 12, amount_from: "statement_balance", estimate_count: 12 },
      },
    }} />);
    expect(screen.getAllByRole("row").slice(1).map((row) => row.textContent)).toEqual([
      "AmountMinimum dueStatement balance",
      "Estimate fromAverage of the last 6Average of the last 12",
    ]);
  });

  it("uses the schedule currency for amounts, tolerances and split lines", () => {
    mockApi({ "GET /categories": ok([]) });
    renderWithProviders(<SuggestionCard suggestion={{
      ...suggestion,
      draft: {
        schedule_id: "schedule-1",
        currency: "EUR",
        current: { amount: "-43", within_amount: "2", lines: [] },
        proposed: { amount: "-48", within_amount: "3", lines: [
          { category: "expenses.supplies", amount: "-48" },
        ] },
      },
    }} />);
    expect(screen.getByRole("row", { name: /Amount -€43\.00 -€48\.00/ })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /€2\.00 €3\.00/ })).toBeInTheDocument();
    expect(screen.getByRole("listitem")).toHaveTextContent("-€48.00");
  });
});

describe("SuggestionCard — schedule", () => {
  it("accepts a schedule suggestion straight into a schedule, with no activation step", async () => {
    const schedule = transferLinkSuggestion({
      id: "s-2",
      kind: "schedule",
      source: "detected",
      confidence: "0.750",
      headline: "Gym: monthly -15.99 on Checking with Gym",
      draft: {
        version: 1,
        name: "Gym",
        account: "assets.checking",
        rrule: "FREQ=MONTHLY;BYMONTHDAY=15",
        dtstart: "2026-05-15",
        amount: "-15.99",
        category: null,
      },
      evidence_summary: {
        count: 3,
        first: "2026-03-15",
        last: "2026-05-15",
        amount_range: { low: "-15.99", high: "-15.99" },
        cadence: "monthly",
      },
    });
    mockApi({
      [DECIDE]: ok({
        suggestion: { ...schedule, status: "accepted" },
        schedule: null,
        rule: null,
      }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={schedule} />);
    // What the score is, as an Explainer Tab reaches (#1114).
    const strength = await focusTip(screen.getByText("Pattern strength 75/100"));
    expect(strength).toHaveTextContent(
      "Pattern strengthA heuristic evidence score, not a probability that the suggestion is correct.",
    );
    expect(strength).toHaveClass("w-72", "bg-card");
    await closeTip();
    expect(screen.getByText(/3 occurrences from Mar 15, 2026 to May 15, 2026/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Create scheduled transaction" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-2" } },
      body: { decision: "accept", reject_scope: "exact" },
    });
    expect(screen.queryByRole("button", { name: /Activate/ })).not.toBeInTheDocument();
  });

  /** A detected gym bill on Checking, filed under Fitness. */
  const gym = transferLinkSuggestion({
    id: "s-gym",
    kind: "schedule",
    source: "detected",
    confidence: "0.750",
    headline: "Gym: monthly -15.99 on Checking with Gym",
    draft: {
      version: 1,
      name: "Gym",
      account: "assets.checking",
      counterparty_account: null,
      rrule: "FREQ=MONTHLY;BYMONTHDAY=15",
      dtstart: "2026-05-15",
      amount: "-15.99",
      payee: "Gym",
      category: "expenses.fitness",
    },
  });
  it("names a proposed schedule's tags, which accepting puts on it (#1728)", () => {
    renderWithProviders(<SuggestionCard suggestion={{ ...gym, draft: { ...gym.draft, tags: ["Lake house", "Work"] } }} />);
    expect(screen.getByText(/Amount: -\$15\.99, tags Lake house, Work\. Pause or edit it/)).toBeInTheDocument();
  });

  const categories = () =>
    mockApi({
      "GET /categories": ok([
        accountOut({ id: "c-1", name: "Fitness", path: "expenses.fitness", type: "category_expense", is_virtual: true }),
        accountOut({ id: "c-2", name: "Health", path: "expenses.health", type: "category_expense", is_virtual: true }),
      ]),
      [DECIDE]: ok({ suggestion: { ...gym, status: "accepted" }, schedule: null, rule: null }),
    });

  it("names the account and picks the category by name, sending its path (#552)", async () => {
    categories();
    const { user } = renderWithProviders(<SuggestionCard suggestion={gym} />);
    expect(await screen.findByText(/scheduled transaction on Checking;/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Edit first" }));
    const picker = screen.getByLabelText("Category, or transfer to");
    await screen.findByRole("option", { name: "Health" });
    expect(picker).toHaveDisplayValue("Fitness"); // the draft's path, read as its name
    await user.selectOptions(picker, "Health");
    await user.click(screen.getByRole("button", { name: "Create with edits" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-gym" } },
      body: { decision: "edit_then_accept", edits: { category: "expenses.health" }, reject_scope: "exact" },
    });
  });

  it("completes the payee when a suggested schedule is edited first (#1591)", async () => {
    categories();
    mockApi({ "GET /payees": ok({ items: [{ payee: "Riverside Gym", count: 4, last_used: "2026-11-02", category: null }] }) });
    const { user } = renderWithProviders(<SuggestionCard suggestion={gym} />);
    await user.click(screen.getByRole("button", { name: "Edit first" }));
    const payee = screen.getByRole("combobox", { name: "Payee" });
    await user.clear(payee);
    await user.type(payee, "riv");
    await user.click(await screen.findByRole("option", { name: "Riverside Gym" }));
    await user.click(screen.getByRole("button", { name: "Create with edits" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-gym" } },
      body: expect.objectContaining({ edits: expect.objectContaining({ payee: "Riverside Gym" }) }),
    });
  });

  it("shows an estimated amount as ≈ −95.00, heard as estimated (#556)", async () => {
    categories();
    const power = {
      ...gym,
      id: "s-power",
      headline: "Example Power: monthly \u2248 \u221295.00 on Checking with Example Power",
      draft: { ...gym.draft, name: "Example Power", amount_type: "estimated", estimate_basis: "rolling_avg_3", amount: "-95.00" },
    };
    const { container } = renderWithProviders(<SuggestionCard suggestion={power} />);
    const headline = await screen.findByText(/^Example Power: monthly/, { selector: "span" });
    expect(shownText(headline)).toBe("Example Power: monthly \u2248 \u221295.00 on Checking with Example Power");
    expect(spokenText(headline)).toBe("Example Power: monthly estimated \u221295.00 on Checking with Example Power");
    const note = screen.getByText(/scheduled transaction on Checking;/);
    expect(shownText(note)).toContain("Amount: \u2248 \u2212$95.00.");
    expect(spokenText(note)).toContain("Amount: estimated \u2212$95.00.");
    expect(container).not.toHaveTextContent("~"); // the old mark is gone
  });

  it("keeps a fixed amount plain (#556)", async () => {
    categories();
    renderWithProviders(<SuggestionCard suggestion={gym} />);
    const note = await screen.findByText(/scheduled transaction on Checking;/);
    expect(note).toHaveTextContent("Amount: -$15.99.");
    expect(note.textContent).not.toContain("\u2248");
  });

  it("turns a transfer target into the draft's counterparty account, clearing the category", async () => {
    categories();
    const { user } = renderWithProviders(<SuggestionCard suggestion={gym} />);
    await user.click(screen.getByRole("button", { name: "Edit first" }));
    await screen.findByRole("option", { name: "Transfer to Rainy Day Savings" });
    await user.selectOptions(screen.getByLabelText("Category, or transfer to"), "Transfer to Rainy Day Savings");
    await user.click(screen.getByRole("button", { name: "Create with edits" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-gym" } },
      body: {
        decision: "edit_then_accept",
        edits: { category: null, counterparty_account: "assets.savings" },
        reject_scope: "exact",
      },
    });
  });

  it("edits an every-4-weeks cadence and switches it to monthly before accepting (#556)", async () => {
    const schedule = transferLinkSuggestion({
      id: "s-3",
      kind: "schedule",
      source: "detected",
      confidence: "0.825",
      headline: "Example subscription: every 4 weeks -24.00 on assets.checking",
      draft: {
        version: 1,
        name: "Example subscription",
        account: "assets.checking",
        rrule: "FREQ=WEEKLY;INTERVAL=4;BYDAY=MO",
        dtstart: "2026-11-09",
        amount: "-24.00",
        category: null,
      },
    });
    mockApi({
      "GET /categories": ok([]),
      [DECIDE]: ok({
        suggestion: { ...schedule, status: "accepted" },
        schedule: null,
        rule: null,
      }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={schedule} />);

    await user.click(screen.getByRole("button", { name: "Edit first" }));
    const repeats = screen.getByLabelText("Repeats");
    expect(repeats).toHaveValue("weeks-4");
    expect(screen.getByLabelText("Day of week")).toHaveValue("MO");

    await user.selectOptions(repeats, "monthly");
    expect(screen.getByLabelText("Day of month")).toHaveValue(1);
    expect(screen.queryByLabelText("Day of week")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Create with edits" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: {
        decision: "edit_then_accept",
        edits: { rrule: "FREQ=MONTHLY;BYMONTHDAY=1" },
        reject_scope: "exact",
      },
    });
  });
});

describe("SuggestionCard — a detected schedule's figures (#1189)", () => {
  const membership = (summary: Record<string, unknown>) =>
    transferLinkSuggestion({
      id: "s-membership",
      kind: "schedule",
      source: "detected",
      confidence: "0.640",
      headline: "Example Gym: yearly -126.00 on Checking with Example Gym",
      draft: {
        version: 1,
        name: "Example Gym",
        account: "assets.checking",
        rrule: "FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=15",
        dtstart: "2026-03-15",
        amount_type: "fixed",
        amount: "-126.00",
        payee: "Example Gym",
        category: null,
      },
      evidence_summary: {
        count: 2,
        first: "2025-03-15",
        last: "2026-03-15",
        amount_range: { low: "-126.00", high: "-120.00" },
        cadence: "yearly",
        latest_amount: "-126.00",
        price_changed: false,
        ...summary,
      },
    });

  it("drafts the latest charge and says what it was before", async () => {
    renderWithProviders(
      <SuggestionCard suggestion={membership({ earlier_amount_range: { low: "-120.00", high: "-120.00" } })} />,
    );
    const note = await screen.findByText(/scheduled transaction on Checking;/);
    expect(shownText(note)).toMatch(/Amount: [-\u2212]\$126\.00, was [-\u2212]\$120\.00\./);
  });

  it("names the range when the earlier charges differed among themselves", async () => {
    renderWithProviders(
      <SuggestionCard suggestion={membership({ count: 3, earlier_amount_range: { low: "-121.00", high: "-120.00" } })} />,
    );
    const note = await screen.findByText(/scheduled transaction on Checking;/);
    expect(shownText(note)).toMatch(
      /Amount: [-\u2212]\$126\.00, earlier [-\u2212]\$121\.00 to [-\u2212]\$120\.00\./,
    );
  });

  it("says nothing more when every earlier charge was the same", async () => {
    renderWithProviders(
      <SuggestionCard suggestion={membership({ earlier_amount_range: { low: "-126.00", high: "-126.00" } })} />,
    );
    const note = await screen.findByText(/scheduled transaction on Checking;/);
    expect(note.textContent).not.toMatch(/was|earlier/);
  });

  it("counts every occurrence and says the table lists only the latest", async () => {
    const months = Array.from({ length: 12 }, (_, i) => ({
      date: `2026-${String(i + 1).padStart(2, "0")}-20`,
      amount: "-49.49",
      transaction_id: `t-${i}`,
    }));
    const phone = membership({
      count: 13,
      first: "2025-12-20",
      last: "2026-12-20",
      amount_range: { low: "-49.49", high: "-49.49" },
      earlier_amount_range: { low: "-49.49", high: "-49.49" },
    });
    mockApi({
      "GET /suggestions/{suggestion_id}": ok({ ...phone, evidence: { occurrences: months, count: 13 } }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={phone} />);
    expect(screen.getByText(/13 occurrences from Dec 20, 2025 to Dec 20, 2026/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "evidence" }));
    expect(await screen.findByText("The latest 12 of 13 occurrences")).toBeInTheDocument();
  });
});

describe("SuggestionCard — match (#246, #705)", () => {
  const UNDO = "POST /suggestions/{suggestion_id}/undo";
  const decided = (status: string, offer: unknown = null) =>
    ok({
      suggestion: matchSuggestion({ status }),
      schedule: null,
      rule: null,
      match: null,
      amount_match_offer: offer,
    });

  it("shows the scheduled row against the bank transaction, the difference in words and a reason badge", async () => {
    const base = matchSuggestion();
    const source = "Average of the last 12 payments";
    renderWithProviders(<SuggestionCard suggestion={{ ...base, draft: { ...base.draft, amount_source: source } }} />);
    expect(screen.getByRole("heading", { name: "City Utilities" })).toBeInTheDocument();
    expect(await screen.findByText("Checking")).toBeInTheDocument();
    expect(screen.getByText("Scheduled")).toBeInTheDocument();
    expect(screen.getByText("Amount differs")).toBeInTheDocument();
    expect(screen.getByText("Bank")).toBeInTheDocument();
    expect(screen.getByText("CITY UTIL AUTOPAY")).toBeInTheDocument();
    // An estimate reads "≈ −$180.00", heard as "estimated".
    const scheduled = screen.getByText("Scheduled").closest("li")!;
    expect(shownText(scheduled)).toContain("≈ −$180.00");
    expect(await focusTip(scheduled.querySelector<HTMLElement>('span[tabindex="0"]')!)).toHaveTextContent(source);
    await closeTip();
    // −95.00 against −180.00 is $85.00 less, 47% of the scheduled amount: a large one.
    const difference = screen.getByText("$85.00 less (47%) · 3 days late");
    expect(difference).toHaveClass("text-warning");
    expect(screen.queryByText(/Pattern strength/)).not.toBeInTheDocument();
    expect(screen.queryByText("detected")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Snooze/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Details" })).toHaveAttribute(
      "href",
      "/selection?id=e-1&id=t-1",
    );
  });

  it("says why Purser asked only when it changes what to check", () => {
    const { unmount } = renderWithProviders(
      <SuggestionCard
        suggestion={matchSuggestion({ draft: { ...matchSuggestion().draft, reason: "ambiguous" } })}
      />,
    );
    expect(screen.getByText("Another bank transaction looks just as likely.")).toBeInTheDocument();
    unmount();
    renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    expect(screen.queryByText(/looks just as likely|its own way/)).not.toBeInTheDocument();
  });

  it("asks about the payee", () => {
    renderWithProviders(
      <SuggestionCard
        suggestion={matchSuggestion({
          draft: {
            ...matchSuggestion().draft,
            reason: "payee",
            posted_description: "CITY UTIL WEB PMT 0612 REF#99812",
          },
        })}
      />,
    );
    expect(
      screen.getByText("Purser isn't sure this is City Utilities. The bank's text doesn't name it the same way."),
    ).toBeInTheDocument();
    // The difference still shows: the payee is not all that can differ.
    expect(screen.getByText("$85.00 less (47%) · 3 days late")).toBeInTheDocument();
  });

  it("confirms, offers the schedule's rule, and sets it", async () => {
    mockApi({
      [DECIDE]: decided("accepted", { schedule_id: "sch-1", confirmed: 3, suggested_percent: "2" }),
      "PATCH /schedules/{schedule_id}": ok({}),
    });
    const onDecided = vi.fn();
    const { user } = renderWithProviders(
      <SuggestionCard suggestion={matchSuggestion()} onDecided={onDecided} />,
    );
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: { decision: "accept", reject_scope: "exact" },
    });
    expect(await screen.findByText("Confirmed.")).toBeInTheDocument();
    expect(onDecided).toHaveBeenCalledWith("accepted", expect.any(Object));
    expect(screen.getByText("Confirm City Utilities automatically from now on?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Within 2%" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/{schedule_id}", {
      params: { path: { schedule_id: "sch-1" } },
      body: { amount_match: "within", within_percent: "2" },
    });
    expect(
      await screen.findByText("City Utilities is now confirmed automatically within 2%."),
    ).toBeInTheDocument();
  });

  it("shows on the card where the difference goes, and confirms with the category chosen (#1836)", async () => {
    const proposal = {
      id: "m-3",
      expected_id: matchSuggestion().draft.expected_id,
      posted_id: matchSuggestion().draft.posted_id,
      schedule_name: "City Utilities",
      recorded_lines: [
        { target: "expenses.power", amount: "-60.00" },
        { target: "expenses.fees", amount: "-35.00", difference: "85.00", scheduled_amount: "-120.00" },
      ],
      difference_placement: {
        amount: "85.00", more: false, against: "scheduled", goes: "line", target: "expenses.fees",
        scheduled_amount: "-120.00", new_amount: "-35.00", can_change: true, can_keep: true,
      },
    };
    mockApi({
      "GET /categories": ok([
        { path: "expenses.power", name: "Power" },
        { path: "expenses.fees", name: "Fees" },
      ]),
      "GET /matching/proposed": ok([proposal]),
      "GET /matching/{match_id}/preview": ok(proposal),
      [DECIDE]: ok({ suggestion: matchSuggestion({ status: "accepted" }) }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    const group = await screen.findByRole("group", { name: "What the match records" });
    expect(group).toHaveTextContent("$85.00 less than scheduled. Goes to: Fees");
    expect(within(group).getByTestId("changed-line")).toHaveTextContent("Fees−$35.00scheduled −$120.00");
    await user.click(within(group).getByRole("button", { name: "Change" }));
    await user.selectOptions(
      await within(group).findByRole("combobox", { name: "Category for the difference" }),
      "expenses.power",
    );
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: { decision: "accept", reject_scope: "exact", difference_category: "expenses.power" },
    });
  });

  it("draws and confirms nothing of a category until the server has answered it, or once it refuses it", async () => {
    const proposed = (target: string) => ({
      id: "m-3", expected_id: matchSuggestion().draft.expected_id, posted_id: matchSuggestion().draft.posted_id,
      schedule_name: "City Utilities",
      recorded_lines: [{ target, amount: "-35.00", difference: "85.00", scheduled_amount: "-120.00" }],
      difference_placement: {
        amount: "85.00", more: false, against: "scheduled", goes: "line", target,
        scheduled_amount: "-120.00", new_amount: "-35.00", can_change: true, can_keep: true,
      },
    });
    const answers: Record<string, (reply: Reply) => void> = {};
    mockApi({
      "GET /categories": ok(["power", "fees", "travel"].map((c) => ({ path: `expenses.${c}`, name: c }))),
      "GET /matching/proposed": ok([proposed("expenses.fees")]),
      "GET /matching/{match_id}/preview": (init) =>
        new Promise<Reply>((resolve) => { answers[String(init.params?.query?.difference_category)] = resolve; }),
      [DECIDE]: ok({ suggestion: matchSuggestion({ status: "accepted" }) }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    const group = await screen.findByRole("group", { name: "What the match records" });
    const confirm = screen.getByRole("button", { name: "Confirm match" });
    await user.click(within(group).getByRole("button", { name: "Change" }));
    const select = await within(group).findByRole("combobox", { name: "Category for the difference" });
    const nothingDrawn = () => {
      expect(group).not.toHaveTextContent(/less than scheduled|Goes to/);
      expect(within(group).queryByTestId("changed-line")).not.toBeInTheDocument();
      expect(confirm).toBeDisabled();
    };
    await user.selectOptions(select, "expenses.power");
    nothingDrawn();
    await act(async () => answers["expenses.power"](ok(proposed("expenses.power"))));
    expect(await within(group).findByText(/Goes to: power/)).toBeInTheDocument();
    expect(confirm).toBeEnabled();
    // The next one: not the figures of the one before.
    await user.selectOptions(select, "expenses.travel");
    nothingDrawn();
    await act(async () => answers["expenses.travel"](fail(422, "That category is closed")));
    expect(await within(group).findByText("That category is closed")).toBeInTheDocument();
    nothingDrawn();
    await user.click(within(group).getByRole("button", { name: "Cancel" }));
    expect(group).toHaveTextContent("Goes to: fees");
    await user.click(confirm);
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: { decision: "accept", reject_scope: "exact" },
    });
  });

  it("forgets the category once the proposal it was chosen for is gone", async () => {
    const proposal = {
      id: "m-3", expected_id: matchSuggestion().draft.expected_id, posted_id: matchSuggestion().draft.posted_id,
      schedule_name: "City Utilities",
      recorded_lines: [{ target: "expenses.fees", amount: "-35.00", difference: "85.00", scheduled_amount: "-120.00" }],
      difference_placement: {
        amount: "85.00", more: false, against: "scheduled", goes: "line", target: "expenses.fees",
        scheduled_amount: "-120.00", new_amount: "-35.00", can_change: true, can_keep: true,
      },
    };
    const routes = {
      "GET /categories": ok([{ path: "expenses.power", name: "Power" }, { path: "expenses.fees", name: "Fees" }]),
      "GET /matching/proposed": ok([proposal]),
      "GET /matching/{match_id}/preview": ok(proposal),
      [DECIDE]: ok({ suggestion: matchSuggestion({ status: "accepted" }) }),
    };
    mockApi(routes);
    const { user, queryClient } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    await user.click(await screen.findByRole("button", { name: "Change" }));
    await user.selectOptions(await screen.findByRole("combobox", { name: "Category for the difference" }), "expenses.power");
    await user.click(screen.getByRole("checkbox", { name: "Use this category from now on" }));
    mockApi({ ...routes, "GET /matching/proposed": ok([]) });
    await act(() => queryClient.invalidateQueries({ queryKey: ["proposed-matches"] }));
    await waitFor(() =>
      expect(screen.queryByRole("group", { name: "What the match records" })).not.toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: { decision: "accept", reject_scope: "exact" },
    });
  });

  it("forgets the category and the tick once the match is confirmed and undone (#1836)", async () => {
    const proposal = {
      id: "m-3", expected_id: matchSuggestion().draft.expected_id, posted_id: matchSuggestion().draft.posted_id,
      schedule_name: "City Utilities",
      recorded_lines: [{ target: "expenses.fees", amount: "-35.00", difference: "85.00", scheduled_amount: "-120.00" }],
      difference_placement: {
        amount: "85.00", more: false, against: "scheduled", goes: "line", target: "expenses.fees",
        scheduled_amount: "-120.00", new_amount: "-35.00", can_change: true, can_keep: true,
      },
    };
    mockApi({
      "GET /categories": ok([{ path: "expenses.power", name: "Power" }, { path: "expenses.fees", name: "Fees" }]),
      "GET /matching/proposed": ok([proposal]),
      "GET /matching/{match_id}/preview": ok(proposal),
      [DECIDE]: ok({ suggestion: matchSuggestion({ status: "accepted" }) }),
      [UNDO]: ok({}),
    });
    const { user, container } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    // The sentence has the figure; the line under the name keeps the days.
    await screen.findByText("$85.00 less than scheduled.");
    expect(container.textContent?.match(/\$85\.00/g)).toHaveLength(1);
    expect(screen.getByText("3 days late")).not.toHaveClass("text-warning");
    await user.click(screen.getByRole("button", { name: "Change" }));
    await user.selectOptions(await screen.findByRole("combobox", { name: "Category for the difference" }), "expenses.power");
    await user.click(screen.getByRole("checkbox", { name: "Use this category from now on" }));
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    await user.click(await screen.findByRole("button", { name: "Undo" }));
    expect(await screen.findByRole("button", { name: "Change" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: { decision: "accept", reject_scope: "exact" },
    });
  });

  const texted = (offer: string | null) =>
    ok({
      suggestion: matchSuggestion({ status: "accepted" }),
      match: { bank_text: { schedule_id: "sch-1", accepted: false, offer } },
    });
  const NEXT_TIME = "Also match this bank text next time";

  it("offers the bank text the schedule does not look for, and adds it as the person leaves it (#1622)", async () => {
    mockApi({ [DECIDE]: texted("ACH DEBIT CTY WTR"), "PATCH /schedules/{schedule_id}": ok({}) });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    expect(screen.queryByLabelText(NEXT_TIME)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    const field = await screen.findByLabelText(NEXT_TIME);
    expect(field).toHaveValue("ACH DEBIT CTY WTR");
    await user.clear(field);
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
    await user.type(field, "CTY WTR ");
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/{schedule_id}", {
      params: { path: { schedule_id: "sch-1" } },
      body: { add_payee_match_text: "CTY WTR" },
    });
    expect(await screen.findByText(/City Utilities now also matches the bank text/)).toHaveTextContent("the bank text CTY WTR.");
    expect(screen.queryByLabelText(NEXT_TIME)).not.toBeInTheDocument();
  });

  it("says why the bank text could not be added", async () => {
    mockApi({
      [DECIDE]: texted("CTY WTR UTIL"),
      "PATCH /schedules/{schedule_id}": fail(422, "a schedule has at most 10 bank texts"),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    await user.click(await screen.findByRole("button", { name: "Add" }));
    expect(await screen.findByText("a schedule has at most 10 bank texts")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "No thanks" }));
    expect(screen.queryByLabelText(NEXT_TIME)).not.toBeInTheDocument();
  });

  it("offers no bank text when the answer names none", async () => {
    mockApi({ [DECIDE]: texted(null) });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(await screen.findByText("Confirmed.")).toBeInTheDocument();
    expect(screen.queryByLabelText(NEXT_TIME)).not.toBeInTheDocument();
  });

  it("offers it on a card a bulk confirm decided", () => {
    renderWithProviders(
      <SuggestionCard
        suggestion={matchSuggestion()}
        outcome="accepted"
        matchOffers={{ bankText: { schedule_id: "sch-1", accepted: false, offer: "CTY WTR UTIL" } }}
      />,
    );
    expect(screen.getByLabelText(NEXT_TIME)).toBeInTheDocument();
  });

  it("undoes a confirm back to the question", async () => {
    mockApi({ [DECIDE]: decided("accepted"), [UNDO]: ok(matchSuggestion()) });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(screen.queryByText(/automatically from now on/)).not.toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Undo" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/undo", {
      params: { path: { suggestion_id: "s-3" } },
    });
    expect(await screen.findByRole("button", { name: "Confirm match" })).toBeInTheDocument();
  });

  it("rejects in one click, then the right row can be picked", async () => {
    mockApi({
      [DECIDE]: decided("rejected"),
      "GET /transactions": ok({
        items: [{ id: "t-9", date: "2026-07-20", payee: "City Utilities", amount: "-180.00" }],
        next_cursor: null,
      }),
      "POST /matching/match": ok({ bank_text: { schedule_id: "sch-1", accepted: false, offer: "CTY WTR UTIL" } }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Not this one" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-3" } },
      body: { decision: "reject", reject_scope: "exact" },
    });
    expect(await screen.findByText("Not this one.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Pick the right one" }));
    await user.click(await screen.findByRole("button", { name: /Jul 20, 2026/ }));
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/match", {
      body: { expected_id: "e-1", posted_id: "t-9" },
    });
    expect(await screen.findByText("Matched to the transaction you picked.")).toBeInTheDocument();
    expect(screen.getByLabelText(NEXT_TIME)).toBeInTheDocument();
  });

  it("shows a bulk decision made outside the card", () => {
    renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} outcome="accepted" />);
    expect(screen.getByText("Confirmed.")).toBeInTheDocument();
  });

  it("shows the server's refusal when the proposal is gone", async () => {
    mockApi({
      [DECIDE]: fail(
        422,
        "this match is no longer proposed — it was decided, or its rows moved on; " +
          "the suggestion is withdrawn",
      ),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={matchSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(await screen.findByText(/no longer proposed/)).toBeInTheDocument();
  });
});

describe("SuggestionCard — the amount changed (decision 197)", () => {
  it("offers to update the amount after a confirm that differs", async () => {
    mockApi({
      [DECIDE]: ok({
        suggestion: matchSuggestion({ status: "accepted" }),
        price_change_offer: { schedule_id: "sch-1", from_amount: "-180.00", to_amount: "-95.00" },
      }),
      "PATCH /schedules/{schedule_id}": ok({}),
    });
    const { user } = renderWithProviders(
      <SuggestionCard
        suggestion={matchSuggestion({ draft: { ...matchSuggestion().draft, reason: "price_changed" } })}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Confirm match" }));
    expect(
      await screen.findByText("Change City Utilities from -$180.00 to -$95.00?"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Update the schedule" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/{schedule_id}", {
      params: { path: { schedule_id: "sch-1" } },
      body: { amount: "-95.00" },
    });
    expect(await screen.findByText("City Utilities is now -$95.00.")).toBeInTheDocument();
  });
});

describe("SuggestionCard — sign change (#638)", () => {
  const signChange = (over: Partial<SuggestionOut> = {}) =>
    matchSuggestion({
      id: "sc-1",
      kind: "sign_change",
      headline:
        "The bank re-sent 3 transactions on Example Brokerage with the opposite sign: it may have changed how it signs amounts",
      draft: {
        version: 1,
        account: "assets.broker",
        account_id: "a-4",
        feed_invert: true,
        count: 3,
        skipped: 3,
        imported: 0,
        first_date: "2026-07-10",
        last_date: "2026-07-12",
        pairs: [
          { date: "2026-07-10", was: "-500.0000", now: "500.0000", original_id: "t-1", outcome: "skipped" },
          { date: "2026-07-12", was: "-25.0000", now: "25.0000", original_id: "t-2", outcome: "skipped" },
        ],
      },
      ...over,
    });

  it("says what happened, shows the pairs and links the feed settings", () => {
    renderWithProviders(<SuggestionCard suggestion={signChange()} />);
    expect(screen.getByText("The bank re-sent 3 transactions with the opposite sign")).toBeInTheDocument();
    expect(screen.getByText(/3 copies skipped/)).toBeInTheDocument();
    expect(screen.getByText("-$500.00")).toBeInTheDocument();
    expect(screen.getByText("$500.00")).toBeInTheDocument();
    expect(screen.getByText("and 1 more")).toBeInTheDocument();
    // The account inverts today: the advice is to turn it off.
    expect(screen.getByText(/turn off/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /feed settings/ })).toHaveAttribute(
      "href",
      "/accounts/a-4?feed_settings=1",
    );
  });

  it("marks a pair whose line you voided (#637)", () => {
    const base = signChange();
    const draft = base.draft as unknown as { pairs: Record<string, unknown>[] };
    renderWithProviders(
      <SuggestionCard
        suggestion={signChange({
          draft: { ...base.draft, pairs: [{ ...draft.pairs[0], voided: true }, draft.pairs[1]] },
        })}
      />,
    );
    expect(screen.getAllByText("(you voided this one; skipped)")).toHaveLength(1);
  });

  it("acknowledges the episode", async () => {
    mockApi({
      [DECIDE]: ok({
        suggestion: signChange({ status: "accepted" }),
        schedule: null,
        rule: null,
        match: null,
      }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={signChange()} />);
    await user.click(screen.getByRole("button", { name: "Acknowledge" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "sc-1" } },
      body: { decision: "accept", reject_scope: "exact" },
    });
    expect(await screen.findByText(/Acknowledged\./)).toBeInTheDocument();
  });
});

describe("matchDifference and confirmableInBulk (#705)", () => {
  const draft = (over: Record<string, unknown> = {}) => ({ ...matchSuggestion().draft, ...over });

  it("words the difference by magnitude, for money in and out", () => {
    expect(matchDifference(draft() as never)).toMatchObject({ text: "$85.00 less (47%) · 3 days late", large: true });
    expect(
      matchDifference(
        draft({ expected_amount: "4628.59", posted_amount: "4635.79", posted_date: "2026-07-14" }) as never,
      ),
    ).toMatchObject({ text: "$7.20 more · 1 day early", large: false });
    expect(
      matchDifference(draft({ posted_amount: "-180.0000", posted_date: "2026-07-15" }) as never).text,
    ).toBe("Same amount");
  });

  it("leaves a large difference or a reason to look closer to the person", () => {
    const small = { posted_amount: "-183.00" };
    expect(confirmableInBulk(matchSuggestion({ draft: draft(small) }))).toBe(true);
    expect(confirmableInBulk(matchSuggestion())).toBe(false); // 47%
    expect(confirmableInBulk(matchSuggestion({ draft: draft({ ...small, reason: "payee" }) }))).toBe(false);
    expect(confirmableInBulk(transferPairSuggestion())).toBe(false);
  });
});

describe("SuggestionCard — agent proposal (#250)", () => {
  it("shows the agent's note and claims no confidence", () => {
    const proposal = transferLinkSuggestion({
      id: "s-3",
      kind: "schedule",
      source: "agent",
      confidence: null,
      headline: "Internet: monthly -80.00 on Checking with Example Fiber",
      draft: {
        version: 1,
        name: "Internet",
        account: "assets.checking",
        rrule: "FREQ=MONTHLY;BYMONTHDAY=3",
        dtstart: "2026-10-03",
        amount: "-80.00",
        category: null,
      },
      evidence_summary: {
        count: 0,
        first: null,
        last: null,
        amount_range: null,
        cadence: null,
        note: "Statement 2026-09: 80.00 due on the 3rd",
      },
    });
    renderWithProviders(<SuggestionCard suggestion={proposal} />);
    expect(screen.getByText("agent")).toBeInTheDocument();
    expect(screen.getByText("Statement 2026-09: 80.00 due on the 3rd")).toBeInTheDocument();
    expect(screen.getByText(/Agent's note:/)).toBeInTheDocument();
    expect(screen.queryByText(/% sure/)).not.toBeInTheDocument();
  });
});

describe("SuggestionCard — transfer pair (#386)", () => {
  const decided = (status: string, transfer: unknown = null) =>
    ok({
      suggestion: transferPairSuggestion({ status }),
      schedule: null,
      rule: null,
      match: null,
      transfer,
    });

  it("shows where the money left and arrived, with no edit and no confidence", async () => {
    renderWithProviders(<SuggestionCard suggestion={transferPairSuggestion()} />);
    expect(screen.getByRole("heading", { name: "Possible transfer" })).toBeInTheDocument();
    expect(screen.getByText("Leaves")).toBeInTheDocument();
    expect(screen.getByText("Arrives")).toBeInTheDocument();
    // Each side's account by name (#552), never by path.
    expect(await screen.findByText("Example Card")).toBeInTheDocument();
    expect(within(screen.getByText("Leaves").closest("li")!).getByText("Checking")).toBeInTheDocument();
    expect(screen.queryByText("liabilities.card")).not.toBeInTheDocument();
    expect(screen.getByText("EXAMPLE BANK WEB DEBIT")).toBeInTheDocument();
    expect(screen.getByText("THANK YOU FOR YOUR REMITTANCE")).toBeInTheDocument();
    expect(screen.getByText("-$250.00")).toBeInTheDocument();
    expect(screen.getByText("$250.00")).toBeInTheDocument();
    expect(screen.getByText(/1 day apart/)).toBeInTheDocument();
    expect(screen.queryByText(/% sure/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();
  });

  it("links the pair as one transfer, with the rule the link offers (decision 241)", async () => {
    mockApi({
      [PREVIEW]: ok(linkPreview({ repeats: true, reason: { linked_before: 2, would_link: 0 } })),
      [DECIDE]: decided("accepted", { merged_transaction_id: "t-merged", rule_id: "r-new", repeats: false }),
    });
    const onDecided = vi.fn();
    const { user } = renderWithProviders(
      <SuggestionCard suggestion={transferPairSuggestion()} onDecided={onDecided} />,
    );
    // No preview before the person asks to link.
    expect(apiMock.POST).not.toHaveBeenCalledWith("/matching/link-preview", expect.anything());
    await user.click(screen.getByRole("button", { name: "Link as transfer…" }));
    const box = await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    expect(box).toBeChecked();
    expect(screen.getByText("You've linked this 3 times.")).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/link-preview", {
      body: { transaction_ids: ["t-out", "t-in"], counts: false },
    });
    await user.click(screen.getByRole("button", { name: "Link as transfer" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-4" } },
      body: {
        decision: "accept",
        reject_scope: "exact",
        create_rule: true,
        link_earlier: false,
        confirm_links: null,
      },
    });
    await waitFor(() => expect(onDecided).toHaveBeenCalledTimes(1));
  });

  it("rejects exactly this pair as not a transfer", async () => {
    mockApi({ [DECIDE]: decided("rejected") });
    const { user } = renderWithProviders(<SuggestionCard suggestion={transferPairSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Reject" }));
    expect(screen.queryByRole("button", { name: /Never/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Not a transfer" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-4" } },
      body: { decision: "reject", reject_scope: "exact" },
    });
  });

  it("snoozes, and shows the server's refusal when the pair moved on", async () => {
    mockApi({
      [DECIDE]: fail(
        422,
        "this pair is no longer a transfer candidate — a row was linked, matched or voided; " +
          "the suggestion is withdrawn",
      ),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={transferPairSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Snooze 30d" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-4" } },
      body: { decision: "snooze", reject_scope: "exact" },
    });
    expect(await screen.findByText(/no longer a transfer candidate/)).toBeInTheDocument();
  });
});

describe("SuggestionCard — split (#590)", () => {
  const names = () =>
    mockApi({
      "GET /categories": ok([
        accountOut({ id: "c-1", name: "Salary", path: "income.salary", type: "category_income", is_virtual: true }),
        accountOut({ id: "c-2", name: "Taxes", path: "expenses.taxes", type: "category_expense", is_virtual: true }),
      ]),
      "GET /accounts": ok([
        accountOut({ id: "a-1", name: "Checking", path: "assets.checking" }),
        accountOut({ id: "a-2", name: "Example 401(k)", path: "assets.retirement" }),
      ]),
    });
  const decided = (status: string) =>
    ok({ suggestion: splitSuggestion({ status }), split_transaction_id: "t-split" });

  it("shows the row and the proposed lines, and accept applies them as shown", async () => {
    names();
    mockApi({ [DECIDE]: decided("accepted") });
    const { user } = renderWithProviders(<SuggestionCard suggestion={splitSuggestion()} />);
    expect(screen.getByText(/like last time/)).toBeInTheDocument();
    expect(await screen.findByText("To Example 401(k)")).toBeInTheDocument();
    expect(screen.getByText("1 bank transaction")).toBeInTheDocument();
    expect(screen.getByText("$4,050.00")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Split like this" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
        params: { path: { suggestion_id: "s-5" } },
        body: { decision: "accept", reject_scope: "exact" },
      }),
    );
  });

  it("names the schedule whose lines it offers, and the difference (#1079)", async () => {
    names();
    const base = splitSuggestion();
    const card = splitSuggestion({
      headline: "Split the 2550.00 transaction of 2026-11-14 on Checking into its schedule's lines",
      draft: {
        ...(base.draft as Record<string, unknown>),
        template_id: null,
        template_amount: null,
        schedule_id: "sch-1",
        schedule: "Example Payroll",
        difference: "50.00",
      },
    });
    renderWithProviders(<SuggestionCard suggestion={card} />);
    expect(await screen.findByText(/the lines of the schedule Example Payroll, \$50\.00 different/)).toBeInTheDocument();
    expect(screen.queryByText(/last time \$/)).not.toBeInTheDocument();
  });

  it("Edit… opens the prefilled editor and accepts the edited lines", async () => {
    names();
    mockApi({
      [DECIDE]: decided("accepted"),
      "GET /transactions/{tx_id}/split/candidates": ok({
        account: "assets.retirement",
        window_days: 7,
        amount: "600.00",
        candidates: [],
      }),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={splitSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Edit…" }));
    const salary = screen.getByRole("textbox", { name: "Line 1 amount" });
    await user.clear(salary);
    await user.type(salary, "4000");
    const taxes = screen.getByRole("textbox", { name: "Line 2 amount" });
    await user.clear(taxes);
    await user.type(taxes, "-850");
    await user.click(screen.getByRole("button", { name: "Save split" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
        params: { path: { suggestion_id: "s-5" } },
        body: {
          decision: "edit_then_accept",
          reject_scope: "exact",
          edits: {
            lines: [
              { target: "income.salary", amount: "4000.00", memo: null, backing_ids: [] },
              { target: "expenses.taxes", amount: "-850.00", memo: "withholding", backing_ids: [] },
              {
                target: "[assets.retirement]",
                amount: "-600.00",
                memo: null,
                backing_ids: ["t-401k"],
              },
            ],
          },
        },
      }),
    );
    expect(apiMock.PUT).not.toHaveBeenCalled();
  });

  it("rejects for good for this payee", async () => {
    names();
    mockApi({ [DECIDE]: decided("rejected") });
    const { user } = renderWithProviders(<SuggestionCard suggestion={splitSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Reject" }));
    await user.click(screen.getByRole("button", { name: "Never for this payee" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
        params: { path: { suggestion_id: "s-5" } },
        body: { decision: "reject", reject_scope: "counterparty" },
      }),
    );
  });
});

const tradeRuleSuggestion = (over: Partial<SuggestionOut> = {}): SuggestionOut =>
  transferLinkSuggestion({
    id: "s-trade",
    kind: "trade_rule",
    source: "mark",
    headline:
      "Mark buy (money out) rows like the one you marked on Example Brokerage as a securities trade, with a rule",
    draft: {
      version: 1,
      account: "assets.broker",
      account_id: "acct-b",
      match_field: "payee_or_description",
      match_mode: "prefix",
      match_text: "Example Buy",
      direction: "debit",
    },
    ...over,
  });

describe("SuggestionCard — trade_rule (#591)", () => {
  it("shows the rule a mark proposes", async () => {
    renderWithProviders(<SuggestionCard suggestion={tradeRuleSuggestion()} />);
    expect(screen.getByText("your mark")).toBeInTheDocument();
    expect(await screen.findByText(/^On Example Brokerage:/)).toBeInTheDocument();
    expect(screen.getByText(/payee or bank text starts with/)).toBeInTheDocument();
    expect(screen.getByText(/money out \(buys\) → Securities trade/)).toBeInTheDocument();
  });

  it("accepts with edits into a draft rule, then activates it on request", async () => {
    mockApi({
      [DECIDE]: ok({
        suggestion: tradeRuleSuggestion({ status: "accepted" }),
        schedule: null,
        rule: ruleOut({ id: "r-9", type: "categorize", securities_trade: true }),
        projected_matches: 4,
      }),
      [SET_STATE]: ok(ruleOut({ id: "r-9", state: "active" })),
    });
    const { user } = renderWithProviders(<SuggestionCard suggestion={tradeRuleSuggestion()} />);
    await user.click(screen.getByRole("button", { name: "Edit & accept" }));
    const text = screen.getByLabelText("Text");
    await user.clear(text);
    await user.type(text, "Example");
    await user.click(screen.getByRole("button", { name: "Create with edits" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-trade" } },
      body: { decision: "edit_then_accept", edits: { match_text: "Example" }, reject_scope: "exact" },
    });
    expect(await screen.findByText(/It matches/)).toBeInTheDocument();
    // History is marked only over REST: the Rules page has no control for it.
    expect(screen.getByText(/applying the rule to history through the REST API/)).toBeInTheDocument();
    expect(screen.getByText("POST /rules/{rule_id}/apply-history")).toBeInTheDocument();
    expect(screen.queryByText(/from the Rules page/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Activate" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/rules/{rule_id}/state", {
      params: { path: { rule_id: "r-9" } },
      body: { state: "active" },
    });
  });
});

describe("SuggestionCard — split_backing (#627)", () => {
  it("names the split, its waiting line and the row, by name", async () => {
    renderWithProviders(<SuggestionCard suggestion={splitBackingSuggestion()} />);
    expect(
      await screen.findByText(/has a split entry on Example 401\(k\) of \$600\.00, waiting for its bank transaction/),
    ).toBeInTheDocument();
    expect(screen.getByText(/The split of Nov 24, 2026 on Checking \(EXAMPLE PAYROLL\)/)).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Bank transaction on Example 401(k)" })).toBeInTheDocument();
    expect(screen.getByText(/exactly the entry's/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Inspect the split and the bank transaction" })).toHaveAttribute(
      "href",
      "/selection?id=tx-split&id=row-1",
    );
  });

  it("matches the row to the split entry on accept, and remembers Not this one exactly", async () => {
    mockApi({
      [PREVIEW]: ok(linkPreview()),
      [DECIDE]: ok({ suggestion: splitBackingSuggestion({ status: "accepted" }) }),
    });
    const onDecided = vi.fn();
    const { user } = renderWithProviders(
      <SuggestionCard suggestion={splitBackingSuggestion()} onDecided={onDecided} />,
    );
    await user.click(screen.getByRole("button", { name: "Match to the split entry…" }));
    const box = await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    expect(box).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Match to the split entry" }));
    await waitFor(() => expect(onDecided).toHaveBeenCalled());
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/link-preview", {
      body: { transaction_ids: ["tx-split", "row-1"], counts: false },
    });
    expect(apiMock.POST).toHaveBeenCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-sb" } },
      body: {
        decision: "accept",
        reject_scope: "exact",
        create_rule: false,
        link_earlier: false,
        confirm_links: null,
      },
    });
    await user.click(screen.getByRole("button", { name: "Not this one" }));
    expect(apiMock.POST).toHaveBeenLastCalledWith("/suggestions/{suggestion_id}/decide", {
      params: { path: { suggestion_id: "s-sb" } },
      body: { decision: "reject", reject_scope: "exact" },
    });
    // Nothing to edit: another row is chosen in the split editor.
    expect(screen.queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();
  });

  it("explains a day's rows that add up to the entry together", async () => {
    const base = splitBackingSuggestion();
    const draft = {
      ...base.draft,
      rows: [
        { id: "row-a", date: "2026-11-26", amount: "250.0000", status: "pending" },
        { id: "row-b", date: "2026-11-26", amount: "350.0000", status: "pending" },
      ],
    };
    renderWithProviders(<SuggestionCard suggestion={splitBackingSuggestion({ draft })} />);
    expect(await screen.findByText(/arrived together and add up to the entry exactly/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Inspect the split and the bank transactions" })).toHaveAttribute(
      "href",
      "/selection?id=tx-split&id=row-a&id=row-b",
    );
  });
});

describe("SuggestionCard — trade_rule (#591)", () => {
  it("says how many rows the rule would mark now (decision 234)", () => {
    const card = transferLinkSuggestion({
      id: "s-trade",
      kind: "trade_rule",
      source: "mark",
      headline: "Mark buy (money out) rows like the one you marked on Example Brokerage",
      draft: {
        version: 1,
        account: "assets.broker",
        account_id: "a-4",
        match_field: "payee_or_description",
        match_mode: "prefix",
        match_text: "Example Buy",
        direction: "debit",
      },
      evidence_summary: { count: 2, first: "2026-05-04", last: "2026-06-04", projected_matches: 3 },
    });
    renderWithProviders(<SuggestionCard suggestion={card} />);
    expect(screen.getByText("Would mark 3 rows now")).toBeInTheDocument();
    expect(screen.getByText(/2 marked row\(s\)/)).toBeInTheDocument();
  });
});

const PAYCHECK = {
  expected_id: "e",
  posted_id: "p",
  account: "assets.checking",
  label: "Example Payroll",
  expected_date: "2026-07-15",
  expected_amount: "4600.0000",
  posted_date: "2026-07-15",
  posted_amount: "4600.0000",
  variance: "0.0000",
};

describe("matchBadges (#1837)", () => {
  // 6.40 less than scheduled and 4 days early; 240.00 more and 2 days late.
  const early = { ...PAYCHECK, posted_amount: "4593.6000", variance: "-6.4000", posted_date: "2026-07-11" };
  const more = { ...PAYCHECK, posted_amount: "4840.0000", variance: "240.0000", posted_date: "2026-07-17" };
  const texts = (draft: object) => matchBadges(draft as never).map((badge) => badge.text);

  it("names the criterion that failed", () => {
    expect(texts({ ...early, reason: "difference", failed: ["date"] })).toEqual(["4 days early"]);
    expect(texts({ ...more, reason: "price_changed", failed: ["amount"], price_changed: false })).toEqual([
      "Amount differs",
    ]);
    expect(texts({ ...early, reason: "price_changed", failed: ["amount", "date"] })).toEqual([
      "Amount differs",
      "4 days early",
    ]);
    expect(texts({ ...early, reason: "estimate", failed: ["date"] })).toEqual(["4 days early"]);
  });

  it("keeps the words for a new price, a competing match, the bank's text and Recommend", () => {
    expect(texts({ ...more, reason: "price_changed", failed: ["amount"], price_changed: true })).toEqual([
      "Price changed",
    ]);
    expect(texts({ ...more, reason: "ambiguous", failed: ["amount"] })).toEqual(["Competing match"]);
    expect(texts({ ...more, reason: "payee", failed: ["bank_text"] })).toEqual(["Check bank text"]);
    const same = { ...PAYCHECK, reason: "recommend", failed: [] };
    expect(texts(same)).toEqual(["Amount and payee match"]);
    const returned = { ...same, reason: "returned" };
    expect(texts({ ...returned, posted_date: "2026-07-16" })).toEqual(["Same amount"]);
    // An entry no schedule made has none to match.
    expect(texts({ ...returned, posted_date: returned.expected_date, schedule_id: null })).toEqual(["Same amount"]);
  });

  it("says a match is as scheduled only at the same amount on the same day", () => {
    const exact = {
      ...PAYCHECK, reason: "returned", failed: [], schedule_id: "s-1", variance: "0.0000",
      posted_amount: PAYCHECK.expected_amount, posted_date: PAYCHECK.expected_date,
    };
    expect(texts(exact)).toEqual(["Matches the schedule"]);
    // $0.50 more, within the schedule's limit: the card's figures say so, and no badge.
    expect(texts({ ...exact, posted_amount: "4600.5000", variance: "0.5000" })).toEqual([]);
    expect(texts({ ...early, reason: "recommend", failed: [] })).toEqual([]);
  });

  it("falls back to the reason on a server that names no criteria", () => {
    expect(texts({ ...early, reason: "difference" })).toEqual(["Amount differs"]);
    expect(texts({ ...more, reason: "price_changed" })).toEqual(["Price changed"]);
  });

  it("says the amount and the days once on a card", () => {
    const card = matchSuggestion();
    card.draft = { ...card.draft, reason: "price_changed", failed: ["amount", "date"], price_changed: true };
    const { container } = renderWithProviders(<SuggestionCard suggestion={card} />);
    expect(container.textContent?.match(/\$85\.00/g)).toHaveLength(1);
    expect(container.textContent?.match(/3 days late/g)).toHaveLength(1);
    expect(container).not.toHaveTextContent(/amount changed/);
    expect(matchCompared({ ...PAYCHECK, reason: "recommend", failed: [] } as never)).toBe("");
    expect(matchCompared({ ...PAYCHECK, reason: "difference", failed: ["date"] } as never)).toBe("Same amount");
  });
});
