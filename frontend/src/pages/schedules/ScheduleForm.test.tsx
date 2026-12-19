import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, mockApi, ok } from "../../test/api";
import { accountOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import ScheduleForm from "./ScheduleForm";

type ScheduleOut = components["schemas"]["ScheduleOut"];

const accounts = [accountOut({ id: "a-1", name: "Checking", path: "assets.checking" })];

const existing = (over: Partial<ScheduleOut> = {}): ScheduleOut => ({
  id: "s-1",
  name: "Example Store",
  payee: "Example Store",
  memo: null,
  account_id: "a-1",
  counterparty_account_id: null,
  category_path: "expenses.shopping",
  rrule: "FREQ=MONTHLY;BYMONTHDAY=2",
  dtstart: "2026-10-02",
  once: false,
  ends_on: null,
  date_type: "fixed",
  amount_type: "fixed",
  amount: "-40.0000",
  estimate_basis: null,
  currency: "USD",
  next_due: "2026-12-02",
  autopost_policy: "wait_for_match",
  amount_match: "exact",
  match_days: 3,
  payee_match: "automatic",
  payee_match_text: null,
  on_difference: "line",
  lines: [],
  source: "manual",
  status: "active",
  ended_at: null,
  ...over,
});

function routes() {
  mockApi({
    "GET /categories": ok([
      accountOut({ id: "c-1", name: "Shopping", path: "expenses.shopping", type: "category_expense", is_virtual: true }),
    ]),
    "GET /accounts": ok(accounts),
    "PATCH /schedules/{schedule_id}": ok(existing()),
  });
}

function patchBody(): Record<string, unknown> {
  const call = apiMock.PATCH.mock.calls.find(([path]) => path === "/schedules/{schedule_id}");
  return (call?.[1] as { body: Record<string, unknown> }).body;
}

describe("ScheduleForm keeps the rule it does not edit (#1116)", () => {
  it("sends no rule when only the amount changed, so UNTIL, EXDATE and RDATE stay", async () => {
    routes();
    const rule = "FREQ=MONTHLY;BYMONTHDAY=2;UNTIL=20271231\nEXDATE:20270102\nRDATE:20270115";
    const { user, getByLabelText, getByRole } = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing({ rrule: rule })} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    const amount = getByLabelText("Amount (negative = money out)");
    await user.clear(amount);
    await user.type(amount, "-45.00");
    await user.click(getByRole("button", { name: "Save" }));

    const body = patchBody();
    expect(body.amount).toBe("-45.00");
    expect(body).not.toHaveProperty("rrule");
  });
});

describe("ScheduleForm cadence changes (#1116)", () => {
  async function editTo(rule: string, change: (u: ReturnType<typeof renderWithProviders>) => Promise<void>) {
    routes();
    const view = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing({ rrule: rule })} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    await change(view);
    await view.user.click(view.getByRole("button", { name: "Save" }));
    return patchBody();
  }

  it("keeps UNTIL, EXDATE and RDATE when the cadence changes", async () => {
    const body = await editTo(
      "FREQ=MONTHLY;BYMONTHDAY=2;UNTIL=20271231\nEXDATE:20270102\nRDATE:20270115",
      async ({ user, getByLabelText }) => {
        const day = getByLabelText("Day of month (1–28)");
        await user.clear(day);
        await user.type(day, "9");
      },
    );
    expect(body.rrule).toBe("FREQ=MONTHLY;BYMONTHDAY=9;UNTIL=20271231\nEXDATE:20270102\nRDATE:20270115");
  });

  it("keeps a COUNT when the cadence changes", async () => {
    const body = await editTo("FREQ=WEEKLY;BYDAY=FR;COUNT=6", async ({ user, getByLabelText }) => {
      await user.selectOptions(getByLabelText("Weekday"), "MO");
    });
    expect(body.rrule).toBe("FREQ=WEEKLY;BYDAY=MO;COUNT=6");
  });

  it("opens a shape the picker cannot write as a custom rule, and keeps it", async () => {
    routes();
    const { user, getByLabelText, getByRole } = renderWithProviders(
      <ScheduleForm
        accounts={accounts}
        existing={existing({ rrule: "FREQ=WEEKLY;INTERVAL=4;BYDAY=TU" })}
        onDone={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    expect(getByLabelText("Repeats")).toHaveValue("custom");
    expect(getByLabelText("Rule (RFC 5545 RRULE)")).toHaveValue("FREQ=WEEKLY;INTERVAL=4;BYDAY=TU");
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody()).not.toHaveProperty("rrule");
  });
});

describe("Ends on (#1116) and Once (#1117)", () => {
  function render(over: Partial<ScheduleOut> = {}, isNew = false) {
    mockApi({
      "GET /categories": ok([
        accountOut({ id: "c-1", name: "Shopping", path: "expenses.shopping", type: "category_expense", is_virtual: true }),
      ]),
      "GET /accounts": ok(accounts),
      "PATCH /schedules/{schedule_id}": ok(existing()),
      "POST /schedules": ok(existing(), 201),
    });
    return renderWithProviders(
      <ScheduleForm accounts={accounts} existing={isNew ? undefined : existing(over)} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
  }

  it("sets an end on an edit as ends_on, and sends no rule", async () => {
    const { user, getByLabelText, getByRole, getByText } = render();
    expect(getByLabelText("Ends")).toHaveValue("never");
    await user.selectOptions(getByLabelText("Ends"), "on");
    expect(getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(getByLabelText("Last date"), "2027-06-30");
    expect(getByText(/Repeats monthly on the 2, until Jun 30, 2027/)).toBeInTheDocument();
    await user.click(getByRole("button", { name: "Save" }));
    const body = patchBody();
    expect(body.ends_on).toBe("2027-06-30");
    expect(body).not.toHaveProperty("rrule");
  });

  it("shows a schedule's end and removes it", async () => {
    const { user, getByLabelText, getByRole } = render({
      rrule: "FREQ=MONTHLY;BYMONTHDAY=2;UNTIL=20271231",
      ends_on: "2027-12-31",
    });
    expect(getByLabelText("Ends")).toHaveValue("on");
    expect(getByLabelText("Last date")).toHaveValue("2027-12-31");
    await user.selectOptions(getByLabelText("Ends"), "never");
    await user.click(getByRole("button", { name: "Save" }));
    const body = patchBody();
    expect(body.ends_on).toBeNull();
    expect(body).not.toHaveProperty("rrule");
  });

  it("creates a one-time schedule with once, no rule and no end", async () => {
    const { user, getByLabelText, getByRole, queryByLabelText, getByText } = render({}, true);
    await user.selectOptions(getByLabelText("Repeats"), "once");
    expect(queryByLabelText("Ends")).not.toBeInTheDocument();
    expect(queryByLabelText("Day of month (1–28)")).not.toBeInTheDocument();
    const on = getByLabelText("On");
    await user.clear(on);
    await user.type(on, "2027-01-02");
    expect(getByText("Happens once on Jan 2, 2027")).toBeInTheDocument();
    await user.type(getByLabelText("Payee"), "Example Store");
    await user.type(getByLabelText("Amount (negative = money out)"), "-500.00");
    await user.click(getByRole("button", { name: "Create" }));
    const post = apiMock.POST.mock.calls.find(([path]) => path === "/schedules");
    const body = (post?.[1] as { body: Record<string, unknown> }).body;
    expect(body).toMatchObject({ once: true, dtstart: "2027-01-02" });
    expect(body).not.toHaveProperty("rrule");
    expect(body).not.toHaveProperty("ends_on");
  });

  it("opens a one-time schedule as Once and edits its amount alone", async () => {
    const { user, getByLabelText, getByRole } = render({
      rrule: "FREQ=DAILY;COUNT=1",
      once: true,
      dtstart: "2027-01-02",
    });
    expect(getByLabelText("Repeats")).toHaveValue("once");
    const amount = getByLabelText("Amount (negative = money out)");
    await user.clear(amount);
    await user.type(amount, "-45.00");
    await user.click(getByRole("button", { name: "Save" }));
    const body = patchBody();
    expect(body).not.toHaveProperty("rrule");
    expect(body).not.toHaveProperty("once");
    expect(body).not.toHaveProperty("ends_on");
  });

  it("makes a schedule one-time on its next due date, never its original start", async () => {
    const { user, getByLabelText, getByRole } = render({ dtstart: "2026-01-02", next_due: "2026-12-02" });
    await user.selectOptions(getByLabelText("Repeats"), "once");
    expect(getByLabelText("On")).toHaveValue("2026-12-02");
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ once: true, dtstart: "2026-12-02" });
  });

  it("makes a schedule with no next due date one-time today", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-05T12:00:00Z") });
    try {
      const { user, getByLabelText } = render({ dtstart: "2026-01-02", next_due: null });
      await user.selectOptions(getByLabelText("Repeats"), "once");
      expect(getByLabelText("On")).toHaveValue("2026-12-05");
    } finally {
      vi.useRealTimers();
    }
  });

  it("makes a one-time schedule repeat without carrying its COUNT=1", async () => {
    const { user, getByLabelText, getByRole } = render({
      rrule: "FREQ=DAILY;COUNT=1",
      once: true,
      dtstart: "2027-01-02",
    });
    await user.selectOptions(getByLabelText("Repeats"), "monthly");
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody().rrule).toMatch(/^FREQ=MONTHLY;BYMONTHDAY=\d+$/);
  });
});

describe("ScheduleForm Advanced: the bank's payee (#1186, decision 224)", () => {
  const PREVIEW = {
    rows: [
      { payee: "Example Gym", description: "EXAMPLE GYM 0042 MEMBERSHIP", last_date: "2026-11-02", count: 3, matches: true },
      { payee: "Example Store", description: "Example Store", last_date: "2026-10-28", count: 1, matches: false },
      { payee: null, description: "ATM WITHDRAWAL", last_date: "2026-10-20", count: 2, matches: false },
    ],
    scanned: 6,
    matched: 3,
  };
  const noVerdict = { ...PREVIEW, rows: PREVIEW.rows.map((r) => ({ ...r, matches: null })), matched: 0 };

  function open(over: Partial<ScheduleOut> = {}, fresh = false, bankPayeeText?: string) {
    routes();
    mockApi({
      "POST /schedules": ok(existing()),
      "GET /schedules/payee-match-preview": (init) =>
        ok((init.params?.query as { text?: string }).text ? PREVIEW : noVerdict),
    });
    return renderWithProviders(
      <ScheduleForm
        accounts={accounts}
        existing={fresh ? undefined : existing(over)}
        bankPayeeText={bankPayeeText}
        onDone={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
  }
  const previewQueries = () =>
    apiMock.GET.mock.calls
      .filter(([path]) => path === "/schedules/payee-match-preview")
      .map(([, init]) => (init as { params: { query: Record<string, unknown> } }).params.query);

  it("is closed by default, asks nothing, and saves the automatic rule with no text", async () => {
    const { user } = open();
    const advanced = screen.getByRole("button", { name: "Advanced" });
    expect(advanced).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Match the bank's payee")).not.toBeInTheDocument();
    expect(previewQueries()).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ payee_match: "automatic", payee_match_text: null });
  });

  it("opens on a schedule that already has a rule, with its text", async () => {
    open({ payee_match: "contains", payee_match_text: "example gym" });
    expect(screen.getByRole("button", { name: "Advanced" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Match the bank's payee")).toHaveValue("contains");
    expect(screen.getByLabelText("Bank payee text (required)")).toHaveValue("example gym");
    await waitFor(() => expect(previewQueries().at(-1)).toEqual({ account: "a-1", mode: "contains", text: "example gym" }));
  });

  it("opens at contains with a payee card's bank text, saving nothing until Save (decision 397)", async () => {
    const { user } = open({}, false, "EXAMPLE GYM MEMBERSHIP");
    expect(screen.getByRole("button", { name: "Advanced" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Match the bank's payee")).toHaveValue("contains");
    expect(screen.getByLabelText("Bank payee text (required)")).toHaveValue("EXAMPLE GYM MEMBERSHIP");
    await waitFor(() =>
      expect(previewQueries().at(-1)).toEqual({ account: "a-1", mode: "contains", text: "EXAMPLE GYM MEMBERSHIP" }),
    );
    expect(apiMock.PATCH).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ payee_match: "contains", payee_match_text: "EXAMPLE GYM MEMBERSHIP" });
  });

  it("lists the account's recent bank descriptions with no verdict while the rule is automatic", async () => {
    const { user } = open();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    expect(screen.getByLabelText("Match the bank's payee")).toHaveValue("automatic");
    expect(
      within(screen.getByLabelText("Match the bank's payee")).getAllByRole("option").map((o) => o.textContent),
    ).toEqual(["Automatic", "Bank payee equals", "Bank payee contains"]);
    expect(screen.queryByLabelText("Bank payee text (required)")).not.toBeInTheDocument();
    // What a rule does is visible help.
    expect(
      screen.getByText(/only\s+bank rows whose payee or bank text pass it can match this schedule; case, accents and\s+punctuation are ignored/),
    ).toBeInTheDocument();

    const preview = screen.getByRole("region", { name: "Recent bank text on this account" });
    const rows = await within(preview).findAllByRole("listitem");
    expect(previewQueries()).toEqual([{ account: "a-1", mode: "automatic" }]);
    // Payee, the description when it differs, the last date and the count.
    expect(rows.map((r) => r.textContent)).toEqual([
      "Example GymEXAMPLE GYM 0042 MEMBERSHIPlast Nov 2, 2026 · 3 rows",
      "Example Storelast Oct 28, 2026 · 1 row",
      "ATM WITHDRAWALlast Oct 20, 2026 · 2 rows",
    ]);
    expect(within(preview).queryByText("matches")).not.toBeInTheDocument();
    expect(within(preview).queryByText(/The rule takes/)).not.toBeInTheDocument();
  });

  it("requires the text of an equals or contains rule, and marks the descriptions the rule takes", async () => {
    const { user } = open();
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    await user.selectOptions(screen.getByLabelText("Match the bank's payee"), "contains");
    const text = screen.getByLabelText("Bank payee text (required)");
    expect(text).toBeRequired();
    expect(text).toBeInvalid();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByText(/Enter the bank payee text to save/)).toBeInTheDocument();

    await user.type(text, "example gym");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    // One read once typing pauses, not one per keystroke.
    await waitFor(() => expect(previewQueries().at(-1)).toEqual({ account: "a-1", mode: "contains", text: "example gym" }));
    expect(previewQueries().filter((q) => q.text !== undefined)).toHaveLength(1);

    const preview = screen.getByRole("region", { name: "Recent bank text on this account" });
    expect(await within(preview).findByText("The rule takes 3 of the 6 recent bank rows.")).toBeInTheDocument();
    const rows = within(preview).getAllByRole("listitem");
    expect(within(rows[0]).getByText("matches")).toBeInTheDocument();
    expect(within(rows[1]).queryByText("matches")).not.toBeInTheDocument();
    expect(within(rows[1]).getByText("does not match")).toHaveClass("sr-only");

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ payee_match: "contains", payee_match_text: "example gym" });
  });

  it("sends the rule when a schedule is created, and null text once it is back to automatic", async () => {
    const { user } = open({}, true);
    await user.type(screen.getByLabelText("Payee"), "Example Gym");
    await user.type(screen.getByLabelText("Amount (negative = money out)"), "-40.00");
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    await user.selectOptions(screen.getByLabelText("Match the bank's payee"), "equals");
    await user.type(screen.getByLabelText("Bank payee text (required)"), "  EXAMPLE GYM 0042 ");
    await user.click(screen.getByRole("button", { name: "Create" }));
    const created = () =>
      (apiMock.POST.mock.calls.filter(([path]) => path === "/schedules").at(-1)?.[1] as { body: Record<string, unknown> }).body;
    expect(created()).toMatchObject({ payee_match: "equals", payee_match_text: "EXAMPLE GYM 0042" });

    await user.selectOptions(screen.getByLabelText("Match the bank's payee"), "automatic");
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({ payee_match: "automatic", payee_match_text: null });
  });

  it("offers the same control on a transfer schedule", async () => {
    const savings = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" });
    routes();
    mockApi({ "GET /accounts": ok([...accounts, savings]), "GET /schedules/payee-match-preview": ok(noVerdict) });
    const { user } = renderWithProviders(
      <ScheduleForm
        accounts={[...accounts, savings]}
        existing={existing({ payee: null, category_path: null, counterparty_account_id: "a-2" })}
        onDone={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Advanced" }));
    await user.selectOptions(screen.getByLabelText("Match the bank's payee"), "equals");
    await user.type(screen.getByLabelText("Bank payee text (required)"), "TRANSFER TO SAVINGS");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({
      counterparty_account: "assets.savings",
      payee_match: "equals",
      payee_match_text: "TRANSFER TO SAVINGS",
    });
  });
});
