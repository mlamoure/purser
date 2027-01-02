import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, type CallInit, fail, mockApi, ok } from "../../test/api";
import { billForm, cardForm } from "../../test/amountForm";
import { accountOut, brief, tagOut } from "../../test/fixtures";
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
  amount_from: "fixed",
  estimate_from: null,
  estimate_count: null,
  statement_close_day: null,
  currency: "USD",
  next_due: "2026-12-02",
  next_due_estimated: false,
  next_amount_estimated: false,
  autopost_policy: "wait_for_match",
  timing_varies: false,
  amount_match: "exact",
  match_days: 3,
  payee_match: "automatic",
  payee_match_texts: [],
  on_difference: "line",
  lines: [],
  source: "manual",
  status: "active",
  ended_at: null,
  ...over,
});

type Preview = components["schemas"]["MatchPreview"];
const PREVIEW_ROUTE = "POST /schedules/match-preview";

const NO_ROWS: Preview = {
  rows: [],
  scanned: 0,
  matched: 0,
  expected_amount: "-40.0000",
  expected_basis: "fixed",
  amount_low: "-40.0000",
  amount_high: "-40.0000",
  transfer_text: null,
};

/** The amount's part of the form (#1900), as the server answers it: a bill's
 * choices, or a card payment's for the Rewards Card. */
const amountRoutes = (over: Partial<ScheduleOut> = {}, isNew = false) => ({
  "GET /schedules/amount-form": (init: CallInit) =>
    ok(
      init.params?.query?.counterparty_account === "liabilities.rewards"
        ? cardForm({ values: { statement_close_day: 24 } })
        : billForm({ values: isNew ? {} : { amount: existing(over).amount } }),
    ),
  "POST /schedules/next-payments": ok({ payments: [] }),
});

/** The typed amount of a bill, once the server has answered. */
const amountField = () => screen.findByLabelText("Fixed amount");

function routes(over: Partial<ScheduleOut> = {}, isNew = false) {
  mockApi({
    ...amountRoutes(over, isNew),
    [PREVIEW_ROUTE]: ok(NO_ROWS),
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
    const { user, getByRole } = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing({ rrule: rule })} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    const amount = await amountField();
    await user.clear(amount);
    await user.type(amount, "-45.00");
    await user.click(getByRole("button", { name: "Save" }));

    const body = patchBody();
    expect(body.amount).toBe("-45.00");
    expect(body).not.toHaveProperty("rrule");
  });
});

describe("ScheduleForm's tags (#1728)", () => {
  const LAKE = tagOut("Lake house");
  const WORK = tagOut("Work");
  const open = (over: Partial<ScheduleOut> = {}) => {
    routes();
    mockApi({ "GET /tags": ok([LAKE, WORK]) });
    return renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing(over)} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
  };

  it("sends the schedule's tags only when they changed, and [] for none", async () => {
    const { user } = open({ tags: [brief(LAKE)] });
    await amountField();
    expect(screen.getByText("Put on each transaction this schedule enters or is matched to.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Memo"), "Cabin");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).not.toHaveProperty("tags");

    apiMock.PATCH.mockClear();
    await user.click(screen.getByRole("button", { name: "Remove Lake house" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBody().tags).toEqual([]));

    apiMock.PATCH.mockClear();
    await user.type(screen.getByRole("combobox", { name: "Tags" }), "work{Enter}");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patchBody().tags).toEqual([WORK.id]));
    // The reads of the unsaved form refuse a field they do not know.
    for (const [path, init] of apiMock.POST.mock.calls) expect((init as CallInit).body, path).not.toHaveProperty("tags");
  });

  it("does not save while a typed tag is neither chosen nor created", async () => {
    const { user } = open();
    await amountField();
    await user.type(screen.getByRole("combobox", { name: "Tags" }), "lak");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(apiMock.PATCH).not.toHaveBeenCalled();
  });

  it("sends a new schedule's tags", async () => {
    routes({}, true);
    mockApi({ "GET /tags": ok([LAKE, WORK]), "POST /schedules": ok(existing(), 201) });
    const { user } = renderWithProviders(<ScheduleForm accounts={accounts} onDone={vi.fn()} onCancel={vi.fn()} />);
    await user.type(await amountField(), "-60.00");
    await user.type(screen.getByLabelText("Payee"), "City Power & Light");
    await user.type(screen.getByRole("combobox", { name: "Tags" }), "lake{Enter}");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/schedules", { body: expect.objectContaining({ tags: [LAKE.id] }) }),
    );
  });
});

describe("ScheduleForm opens a stored amount as a person would type it (#1622)", () => {
  it("drops the trailing zeros the server stores, and keeps other decimals", async () => {
    routes();
    const first = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing()} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(await amountField()).toHaveValue("-40.00");
    first.unmount();
    routes({ amount: "-40.1250" });
    renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing({ amount: "-40.1250" })} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(await amountField()).toHaveValue("-40.125");
  });
});

describe("ScheduleForm cadence changes (#1116)", () => {
  async function editTo(rule: string, change: (u: ReturnType<typeof renderWithProviders>) => Promise<void>) {
    routes();
    const view = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing({ rrule: rule })} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    await amountField();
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
    await amountField();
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
      ...amountRoutes(over, isNew),
      [PREVIEW_ROUTE]: ok(NO_ROWS),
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
    await amountField();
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
    await amountField();
    await user.click(getByRole("button", { name: "Save" }));
    const body = patchBody();
    expect(body.ends_on).toBeNull();
    expect(body).not.toHaveProperty("rrule");
  });

  it("creates a one-time schedule with once, no rule and no end", async () => {
    const { user, getByLabelText, getByRole, queryByLabelText, getByText } = render({}, true);
    await user.selectOptions(await screen.findByLabelText("Repeats"), "once");
    expect(queryByLabelText("Ends")).not.toBeInTheDocument();
    expect(queryByLabelText("Day of month (1–28)")).not.toBeInTheDocument();
    const on = getByLabelText("On");
    await user.clear(on);
    await user.type(on, "2027-01-02");
    expect(getByText("Happens once on Jan 2, 2027")).toBeInTheDocument();
    await user.type(getByLabelText("Payee"), "Example Store");
    await user.type(await amountField(), "-500.00");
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
    const amount = await amountField();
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
    await amountField();
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ once: true, dtstart: "2026-12-02" });
  });

  it("starts a new schedule on the household evening, including the monthly and yearly defaults", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-02-28T20:00:00-05:00") });
    try {
      mockApi({ "GET /clock": ok({ ledger_today: "2026-02-28", timezone: "America/New_York" }) });
      const { user } = render({}, true);
      expect(await screen.findByLabelText("Starts from")).toHaveValue("2026-02-28");
      expect(screen.getByLabelText("Day of month (1–28)")).toHaveValue(28);
      await user.selectOptions(screen.getByLabelText("Repeats"), "yearly");
      expect(screen.getByLabelText("Month (1–12)")).toHaveValue(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("makes a schedule with no next due date one-time today", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-05T12:00:00Z") });
    try {
      mockApi({ "GET /clock": ok({ ledger_today: "2026-12-05", timezone: "UTC" }) });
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
    await amountField();
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody().rrule).toMatch(/^FREQ=MONTHLY;BYMONTHDAY=\d+$/);
  });
});

const savings = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" });
const rewards = accountOut({
  id: "a-3", name: "Rewards Card", path: "liabilities.rewards", type: "credit_card", statement_close_day: 24,
});
const everyAccount = [...accounts, savings, rewards];

function open(over: Partial<ScheduleOut> | null = {}, preview: Preview | ((init: CallInit) => Preview) = NO_ROWS, more: Parameters<typeof mockApi>[0] = {}) {
  routes(over ?? {}, over === null);
  mockApi({
    "GET /accounts": ok(everyAccount),
    "POST /schedules": ok(existing(), 201),
    [PREVIEW_ROUTE]: (init) => ok(typeof preview === "function" ? preview(init) : preview),
    ...more,
  });
  return renderWithProviders(
    <ScheduleForm
      accounts={everyAccount}
      existing={over === null ? undefined : existing(over)}
      onDone={vi.fn()}
      onCancel={vi.fn()}
    />,
  );
}

const group = (name: string) => within(screen.getByRole("region", { name }));
const matching = () => group("How Purser matches it to a transaction");
const asked = () =>
  apiMock.POST.mock.calls
    .filter(([path]) => path === "/schedules/match-preview")
    .map(([, init]) => (init as { body: Record<string, unknown> }).body);
const created = () =>
  (apiMock.POST.mock.calls.filter(([path]) => path === "/schedules").at(-1)?.[1] as { body: Record<string, unknown> })
    .body;

describe("ScheduleForm: three groups, everything in sight (#1622)", () => {
  it("draws the groups in order, with no Advanced panel", async () => {
    open(null);
    await screen.findByLabelText("Repeats");
    expect(screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual([
      "What it is",
      "When it happens",
      "How Purser matches it to a transaction",
    ]);
    expect(screen.queryByRole("button", { name: "Advanced" })).not.toBeInTheDocument();
    expect(group("What it is").getByText("What the transaction is called once it is matched.")).toBeInTheDocument();
    expect(group("What it is").getByRole("button", { name: "Split…" })).toBeInTheDocument();
    for (const label of ["Repeats", "Day of month (1–28)", "Starts from", "Ends"])
      expect(group("When it happens").getByLabelText(label)).toBeInTheDocument();
    expect(group("When it happens").getByLabelText("Enter automatically on the due date")).toBeChecked();
    expect(screen.queryByLabelText("Date certainty")).not.toBeInTheDocument();
    for (const label of ["Bank text", "Amount", "Date"])
      expect(matching().getByLabelText(label)).toBeInTheDocument();
  });

  it("shows the custom rule's field where the choice is made", async () => {
    const { user } = open(null);
    await user.selectOptions(await screen.findByLabelText("Repeats"), screen.getByRole("option", { name: "Custom rule" }));
    const rule = group("When it happens").getByLabelText("Rule (RFC 5545 RRULE)");
    expect(rule).toHaveValue("");
    expect(screen.getByText("Repeats by the rule you write.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Payee"), "Example Gym");
    expect(screen.getByText("Enter the repeat rule to save.")).toBeInTheDocument();
    await user.type(await amountField(), "-25.00");
    await user.type(rule, "FREQ=DAILY;INTERVAL=10");
    expect(screen.getByText("Repeats every 10 days")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });

  it("completes the payee from the schedule's account and leaves the category alone (#1591)", async () => {
    const { user } = open(null);
    mockApi({ "GET /payees": ok({ items: [{ payee: "Example Gym", count: 4, last_used: "2026-11-02", category: "expenses.fitness" }] }) });
    const category = await screen.findByLabelText("Category, or transfer to");
    const before = (category as HTMLSelectElement).value;
    await user.type(screen.getByLabelText("Payee"), "gym");
    await user.click(await screen.findByRole("option", { name: "Example Gym" }));
    expect(screen.getByLabelText("Payee")).toHaveValue("Example Gym");
    expect(category).toHaveValue(before);
    expect(apiMock.GET).toHaveBeenCalledWith("/payees", expect.objectContaining({
      params: { query: { q: "gym", limit: 8, account: "assets.checking" } },
    }));
  });
});

describe("ScheduleForm: the bank text (#1622)", () => {
  it("looks like the payee by default, says which words, and follows the payee", async () => {
    const { user } = open(null);
    await screen.findByLabelText("Repeats");
    expect(matching().getByLabelText("Bank text")).toHaveValue("automatic");
    expect(within(matching().getByLabelText("Bank text")).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Looks like the payee",
      "Contains any of",
      "Is exactly",
    ]);
    await user.type(screen.getByLabelText("Memo"), "family plan");
    expect(matching().getByText(/The bank's text has the words/)).toHaveTextContent("family plan.");
    await user.type(screen.getByLabelText("Payee"), "Example Gym");
    expect(matching().getByText(/The bank's text has the words/)).toHaveTextContent(
      "The bank's text has the words Example Gym.",
    );
  });

  it("takes several texts, one of them also inside a longer word", async () => {
    const { user } = open(null);
    await user.type(await amountField(), "-25.00");
    await user.type(screen.getByLabelText("Payee"), "City Water");
    await user.selectOptions(matching().getByLabelText("Bank text"), "contains");
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    expect(screen.getByText("Enter a bank text to save, or choose Looks like the payee.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Bank text 1"), " CITY WATER ");
    await user.click(screen.getByRole("button", { name: "Add text" }));
    await user.type(screen.getByLabelText("Bank text 2"), "CTY");
    await user.click(screen.getByRole("checkbox", { name: "Also inside a longer word, bank text 2" }));
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
    expect(
      screen.getByText("A text looked for inside a longer word needs at least four letters or digits."),
    ).toBeInTheDocument();
    await user.type(screen.getByLabelText("Bank text 2"), "WTR");
    // A blank text is left out.
    await user.click(screen.getByRole("button", { name: "Add text" }));
    await user.click(screen.getByRole("button", { name: "Create" }));
    const texts = [
      { text: "CITY WATER", anywhere: false },
      { text: "CTYWTR", anywhere: true },
    ];
    expect(created()).toMatchObject({ payee_match: "contains", payee_match_texts: texts });
    expect(created()).not.toHaveProperty("payee_match_text");
    await waitFor(() => expect(asked().at(-1)).toMatchObject({ payee_match: "contains", payee_match_texts: texts }));

    await user.click(screen.getByRole("button", { name: "Remove bank text 1" }));
    expect(screen.getByLabelText("Bank text 1")).toHaveValue("CTYWTR");
  });

  it("stops at ten texts", () => {
    open({
      payee_match: "contains",
      payee_match_texts: Array.from({ length: 10 }, (_, i) => ({ text: `WORD ${i}`, anywhere: false })),
    });
    expect(screen.getByRole("button", { name: "Add text" })).toHaveAttribute("aria-disabled", "true");
  });

  it("takes one exact text, and none once it looks like the payee again", async () => {
    const { user } = open({ payee_match: "equals", payee_match_texts: [{ text: "EXAMPLE GYM 0042", anywhere: false }] });
    expect(screen.getByLabelText("Bank text, exactly")).toHaveValue("EXAMPLE GYM 0042");
    await user.selectOptions(matching().getByLabelText("Bank text"), "automatic");
    await amountField();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ payee_match: "automatic", payee_match_texts: [] });
  });

  it("saves the criteria of an edit that changes nothing as they were", async () => {
    const { user } = open({
      amount_match: "within",
      within_percent: "25.00",
      match_days: 2,
      payee_match: "contains",
      payee_match_texts: [{ text: "example gym", anywhere: true }],
    });
    await amountField();
    await user.click(screen.getByRole("button", { name: "Save" }));
    const body = patchBody();
    expect(body).toMatchObject({
      amount_match: "within",
      within_amount: null,
      within_percent: "25.00",
      match_days: 2,
      payee_match: "contains",
      payee_match_texts: [{ text: "example gym", anywhere: true }],
    });
    for (const untouched of ["rrule", "ends_on", "once", "lines", "payee_match_text", "add_payee_match_text", "date_type"])
      expect(body).not.toHaveProperty(untouched);
  });

  it("names the other account on a transfer with no payee", async () => {
    const transfer = { payee: null, category_path: null, counterparty_account_id: "a-2" };
    const answer = { ...NO_ROWS, transfer_text: { account_name: "Savings", transfer_words: false } };
    const first = open(transfer, answer);
    expect(within(matching().getByLabelText("Bank text")).getAllByRole("option")[0]).toHaveTextContent(
      "Names the other account",
    );
    expect(await matching().findByText(/The bank's text has the name/)).toHaveTextContent(
      "The bank's text has the name Savings.",
    );
    expect(asked().at(-1)).toMatchObject({ counterparty_account: "assets.savings", payee: null });
    first.unmount();

    const receiving = open(transfer, { ...answer, transfer_text: { account_name: "Savings", transfer_words: true } });
    expect(await matching().findByText(/The bank's text has the name/)).toHaveTextContent(
      "The bank's text has the name Savings, or a word such as payment or transfer.",
    );
    receiving.unmount();

    // One an agent gave a payee is found by it.
    open({ ...transfer, payee: "Example Savings Plan" });
    expect(matching().getByText(/The bank's text has the words/)).toHaveTextContent("Example Savings Plan");
    expect(within(matching().getByLabelText("Bank text")).getAllByRole("option")[0]).toHaveTextContent(
      "Looks like the payee",
    );
  });
});

describe("ScheduleForm: the amount in figures (#1622)", () => {
  const result = () => matching().getByTestId("amount-result");
  const range = (low: string | null, high: string | null, expected: string | null = "-86.0000"): Preview => ({
    ...NO_ROWS,
    expected_amount: expected,
    amount_low: low,
    amount_high: high,
  });
  const byMode = (init: CallInit): Preview => {
    const { amount_match, amount } = init.body as { amount_match: string; amount?: string | null };
    if (amount == null) return range(null, null, null);
    if (amount_match === "any") return range(null, null);
    return amount_match === "within" ? range("-107.5000", "-64.5000") : range("-86.0000", "-86.0000");
  };

  it("says what a fixed amount matches", async () => {
    const { user } = open(null, byMode);
    await waitFor(() => expect(result()).toHaveTextContent("Enter the amount above."));
    await user.type(await amountField(), "-86.00");
    await waitFor(() => expect(result()).toHaveTextContent("Matches only −$86.00"));
    await user.selectOptions(matching().getByLabelText("Amount"), "within");
    await user.type(screen.getByLabelText("Payee"), "City Water");
    expect(screen.getByText("Enter an amount or a percent to save.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Give or take, as a percent"), "25");
    await waitFor(() => expect(result()).toHaveTextContent("Matches −$107.50 to −$64.50"));
    expect(asked().at(-1)).toMatchObject({ within_percent: "25", within_amount: null, amount: "-86.00" });
    await user.selectOptions(matching().getByLabelText("Amount"), "any");
    expect(result()).toHaveTextContent("The amount above is not compared.");
  });

  it("says what an estimate matches now, and switching the kind sets the option", async () => {
    const { user } = open(null, byMode);
    await amountField();
    await user.selectOptions(group("What it is").getByRole("combobox", { name: "Amount" }), "estimate");
    expect(matching().getByLabelText("Amount")).toHaveValue("any");
    await user.type(screen.getByLabelText("Amount until there are past payments"), "-86.00");
    await user.selectOptions(matching().getByLabelText("Amount"), "exact");
    await waitFor(() => expect(result()).toHaveTextContent("Matches the estimate only, now −$86.00"));
    await user.selectOptions(matching().getByLabelText("Amount"), "within");
    await user.type(screen.getByLabelText("Give or take, as an amount"), "21.50");
    await waitFor(() => expect(result()).toHaveTextContent("Around the estimate, now −$107.50 to −$64.50"));
    await user.selectOptions(group("What it is").getByRole("combobox", { name: "Amount" }), "fixed");
    expect(matching().getByLabelText("Amount")).toHaveValue("exact");
  });

  it("asks with no amount while what is typed is not one yet", async () => {
    const { user } = open(null, byMode);
    await user.type(await amountField(), "-");
    await waitFor(() => expect(asked().length).toBeGreaterThan(0));
    expect(asked().every((body) => body.amount === null)).toBe(true);
  });
});

describe("ScheduleForm: recent bank transactions (#1622)", () => {
  const row = (id: string, over: Partial<Preview["rows"][number]> = {}): Preview["rows"][number] => ({
    transaction_id: id,
    date: "2026-12-15",
    payee: null,
    description: "CITY WATER UTIL PMT",
    amount: "-84.2000",
    bank_text_agrees: true,
    amount_agrees: true,
    date_agrees: true,
    matches: true,
    ...over,
  });
  const miss = (id: string, text: boolean, amount: boolean, date: boolean) =>
    row(id, { bank_text_agrees: text, amount_agrees: amount, date_agrees: date, matches: false });
  const PREVIEW: Preview = {
    ...NO_ROWS,
    scanned: 61,
    matched: 1,
    rows: [
      row("t-1", { payee: "City Water" }),
      miss("t-2", false, true, true),
      miss("t-3", true, false, true),
      miss("t-4", true, true, false),
      miss("t-5", true, false, false),
      miss("t-6", false, false, true),
      miss("t-7", false, true, false),
      miss("t-8", false, false, false),
    ],
  };
  const region = () => within(screen.getByRole("region", { name: "Recent bank transactions on this account" }));

  it("marks each one, or says which criteria differ, and counts them", async () => {
    open({ id: "s-1" }, PREVIEW);
    expect(await region().findByText("1 of 61 match")).toBeInTheDocument();
    const rows = region().getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("Dec 15, 2026City Water CITY WATER UTIL PMT−$84.20matches");
    expect(rows.slice(1).map((r) => within(r).getAllByRole("cell").at(-1)?.textContent)).toEqual([
      "bank text differs",
      "amount differs",
      "date differs",
      "amount and date differ",
      "bank text and amount differ",
      "bank text and date differ",
      "bank text, amount and date differ",
    ]);
    expect(asked()[0]).toMatchObject({
      account: "assets.checking",
      schedule_id: "s-1",
      once: false,
      rrule: "FREQ=MONTHLY;BYMONTHDAY=2",
      payee: "Example Store",
    });
  });

  it("asks once typing pauses, and keeps the last answer meanwhile", async () => {
    const { user } = open({}, PREVIEW);
    await region().findByText("1 of 61 match");
    const before = asked().length;
    await user.type(screen.getByLabelText("Memo"), "family plan");
    expect(region().getByText("1 of 61 match")).toBeInTheDocument();
    await waitFor(() => expect(asked().at(-1)).toMatchObject({ memo: "family plan" }));
    expect(asked()).toHaveLength(before + 1);
    expect(apiMock.PATCH).not.toHaveBeenCalled();
  });

  it("compares a one-time schedule with its day", async () => {
    const { user } = open(null, PREVIEW);
    await user.selectOptions(await screen.findByLabelText("Repeats"), "once");
    await waitFor(() => expect(asked().at(-1)).toMatchObject({ once: true }));
    expect(asked().at(-1)).not.toHaveProperty("rrule");
  });

  it("says when there are none, and when they could not be compared", async () => {
    const none = open();
    expect(await region().findByText("None in the last 180 days.")).toBeInTheDocument();
    none.unmount();
    routes();
    mockApi({ [PREVIEW_ROUTE]: fail(422, "rrule is not a repeat rule") });
    renderWithProviders(<ScheduleForm accounts={accounts} existing={existing()} onDone={vi.fn()} onCancel={vi.fn()} />);
    expect(await region().findByText("Could not compare them: rrule is not a repeat rule")).toBeInTheDocument();
  });
});

describe("Timing varies", () => {
  it("waits for the bank and saves the choice without changing the ordinary entry policy", async () => {
    routes();
    const { user, getByRole, getByText } = renderWithProviders(
      <ScheduleForm
        accounts={accounts}
        existing={existing({ timing_varies: false, autopost_policy: "auto_post" })}
        onDone={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    await amountField();
    const varies = getByRole("checkbox", { name: "Timing varies" });
    const enter = getByRole("checkbox", { name: "Enter automatically on the due date" });
    expect(varies).not.toBeChecked();
    expect(enter).toBeChecked();
    await user.click(varies);
    expect(enter).not.toBeChecked();
    expect(enter).toBeDisabled();
    expect(getByText(/Purser waits for the bank transaction/)).toBeVisible();
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ timing_varies: true, autopost_policy: "auto_post" });
  });

  it("shows the server's figures, and restores the days field when switched off", async () => {
    mockApi({
      ...amountRoutes(),
      [PREVIEW_ROUTE]: ok({
        ...NO_ROWS,
        timing_window: { due_date: "2026-12-02", early_days: 7, late_days: 0 },
      }),
      "GET /categories": ok([]),
      "GET /accounts": ok(accounts),
      "PATCH /schedules/{schedule_id}": ok(existing()),
    });
    const { user, findByText, getByLabelText, getByRole, queryByText } = renderWithProviders(
      <ScheduleForm
        accounts={accounts}
        existing={existing({ timing_varies: true, match_days: 2 })}
        onDone={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    expect(await findByText("7 days early")).toBeVisible();
    expect(queryByText(/0 days late/)).toBeNull();
    await user.click(getByRole("checkbox", { name: "Timing varies" }));
    expect(getByLabelText("Date", { exact: true })).toHaveValue(2);
    await user.click(getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ timing_varies: false, match_days: 2 });
  });
});

describe("ScheduleForm: Amount and Estimate from (#1900)", () => {
  const PAYMENTS: components["schemas"]["NextPaymentOut"][] = [
    { date: "2027-01-28", amount: "-351.0000", amount_estimated: false, amount_source: "Statement closed Jan 5" },
    {
      date: "2027-02-28",
      amount: "-376.2200",
      amount_estimated: true,
      amount_source: "50.00 charged so far, plus 12.55 a day until Feb 5",
    },
    { date: "2027-03-28", amount: null, amount_estimated: false, amount_source: "No estimate" },
  ];
  const what = () => group("What it is");
  const options = (label: string) =>
    within(what().getByRole("combobox", { name: label })).getAllByRole("option").map((o) => o.textContent);
  const previewed = () =>
    apiMock.POST.mock.calls
      .filter(([path]) => path === "/schedules/next-payments")
      .map(([, init]) => (init as { body: Record<string, unknown> }).body);

  /** The form on a new payment from Checking to the Rewards Card. */
  async function payTheCard(form = cardForm({ values: { statement_close_day: 24 } })) {
    const view = open(null);
    mockApi({ "GET /schedules/amount-form": (init) => ok(init.params?.query?.counterparty_account ? form : billForm()) });
    await screen.findByRole("option", { name: "Transfer to Rewards Card" });
    await view.user.selectOptions(screen.getByLabelText("Category, or transfer to"), "[liabilities.rewards]");
    await screen.findByRole("option", { name: "Statement balance" });
    return view;
  }

  /** An edit of a saved payment to the Rewards Card. */
  async function editCard(form: ReturnType<typeof cardForm>) {
    const view = open({ payee: null, category_path: null, counterparty_account_id: "a-3", amount_match: "any" }, NO_ROWS, {
      "GET /schedules/amount-form": ok(form),
    });
    await screen.findByRole("option", { name: "Statement balance" });
    return view;
  }

  it("asks a bill for a fixed amount, or for where its estimate comes from", async () => {
    const { user } = open(null);
    await amountField();
    expect(options("Amount")).toEqual(["Fixed amount", "Estimate"]);
    expect(what().getByText("Negative = money out")).toBeInTheDocument();
    expect(what().queryByLabelText("Estimate from")).not.toBeInTheDocument();

    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Estimate");
    expect(options("Estimate from")).toEqual([
      "The last payment",
      "Average of the last",
      "Same time last year",
      "An amount I type",
    ]);
    expect(what().getByLabelText("Estimate from")).toHaveValue("average");
    expect(what().getByLabelText("How many payments")).toHaveValue(3);
    await user.clear(what().getByLabelText("How many payments"));
    await user.type(what().getByLabelText("How many payments"), "8");
    await user.type(what().getByLabelText("Amount until there are past payments"), "-90.00");
    await user.type(screen.getByLabelText("Payee"), "Example Electric");
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({
      amount_from: "estimate",
      estimate_from: "average",
      estimate_count: 8,
      amount: "-90.00",
      amount_match: "any",
    });
    for (const old of ["amount_type", "estimate_basis", "payment_amount", "later_estimate", "later_window", "date_type"])
      expect(created()).not.toHaveProperty(old);
  });

  it("sends a typed estimate as one, and asks for its amount first", async () => {
    const { user } = open(null);
    await amountField();
    await user.type(screen.getByLabelText("Payee"), "Example Gas");
    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Estimate");
    await user.selectOptions(what().getByLabelText("Estimate from"), "An amount I type");
    expect(what().queryByLabelText("Amount until there are past payments")).not.toBeInTheDocument();
    expect(screen.getByText("Enter the amount to save.")).toBeInTheDocument();
    await user.type(what().getByLabelText("An amount I type"), "-60.00");
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({ amount_from: "estimate", estimate_from: "typed", amount: "-60.00" });
    expect(created()).not.toHaveProperty("estimate_count");
  });

  it("starts a card payment at its statement, and leaves the card's day alone", async () => {
    const { user } = await payTheCard();
    expect(what().queryByLabelText("Payee")).not.toBeInTheDocument();
    expect(what().queryByRole("button", { name: "Split…" })).not.toBeInTheDocument();
    expect(options("Amount")).toEqual(["Statement balance", "Current balance", "Minimum due", "Fixed amount"]);
    expect(what().getByLabelText("Statement closes on day")).toHaveValue("24");
    expect(what().getByLabelText("Estimate from")).toHaveValue("average");
    expect(what().getByLabelText("How many statements")).toHaveValue(6);
    expect(matching().getByLabelText("Amount")).toHaveValue("any");
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({
      counterparty_account: "liabilities.rewards",
      amount_from: "statement_balance",
      estimate_from: "average",
      estimate_count: 6,
    });
    expect(created()).not.toHaveProperty("statement_close_day");
  });

  it("offers the day the card's payments suggest, and saves it with the schedule", async () => {
    const { user } = await payTheCard(cardForm({ suggested: 14 }));
    expect(what().getByText("Day 14: 9 of 12 payments")).toBeInTheDocument();
    expect(what().getByText("Without it, every payment takes Estimate from.")).toBeInTheDocument();
    await user.click(what().getByRole("button", { name: "Use day 14" }));
    expect(what().getByLabelText("Statement closes on day")).toHaveValue("14");
    expect(what().queryByText("Day 14: 9 of 12 payments")).not.toBeInTheDocument();
    await waitFor(() => expect(previewed().at(-1)).toMatchObject({ statement_close_day: 14 }));
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({ statement_close_day: 14 });
  });

  it("reads this schedule's payments until the closing day is known, then statements", async () => {
    const { user } = await payTheCard(cardForm({ suggested: 14, history: true, payments: false }));
    expect(what().getByLabelText("How many payments")).toHaveValue(6);
    expect(options("Estimate from")[0]).toBe("The last payment");
    expect(what().getByLabelText("Amount until there are past payments")).toBeInTheDocument();
    await user.click(what().getByRole("button", { name: "Use day 14" }));
    expect(what().getByLabelText("How many statements")).toHaveValue(6);
    expect(options("Estimate from")[0]).toBe("The last statement");
    expect(what().queryByLabelText("Amount until there are past payments")).not.toBeInTheDocument();
    // Current balance does not ask for the day, so the card still has none.
    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Current balance");
    expect(what().getByLabelText("How many payments")).toHaveValue(6);
  });

  it("needs a day of the month for the statement", async () => {
    const { user } = await payTheCard();
    const day = what().getByLabelText("Statement closes on day");
    await user.clear(day);
    await user.type(day, "32");
    expect(screen.getByText("Enter a day from 1 to 31 for the statement.")).toBeInTheDocument();
    await user.clear(day);
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({ statement_close_day: null });
  });

  it("estimates an empty minimum due, and asks nothing more once it is typed", async () => {
    const { user } = await payTheCard(cardForm({ values: { statement_close_day: 24 }, history: true }));
    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Minimum due");
    expect(
      what().getByText("Leave it empty and Purser estimates 40.00, or 1% of the statement when that is more."),
    ).toBeInTheDocument();
    expect(options("Estimate from")).toEqual(["The last statement", "Average of the last", "Same time last year"]);
    await user.type(what().getByRole("textbox", { name: "Minimum due" }), "35.00");
    expect(what().queryByLabelText("Estimate from")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({ amount_from: "minimum_due", amount: "35.00" });
    expect(created()).not.toHaveProperty("estimate_from");
  });

  it("empties a saved minimum", async () => {
    const { user } = await editCard(
      cardForm({ values: { amount_from: "minimum_due", estimate_from: null, estimate_count: null, amount: "35.0000" } }),
    );
    await user.clear(what().getByRole("textbox", { name: "Minimum due" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(patchBody()).toMatchObject({ amount_from: "minimum_due", estimate_from: "average", amount: null });
  });

  it("does not take a fixed payment's amount for the minimum", async () => {
    const { user } = await editCard(
      cardForm({ values: { amount_from: "fixed", estimate_from: null, estimate_count: null, amount: "250.0000" } }),
    );
    expect(what().getByLabelText("Fixed amount")).toHaveValue("250.00");
    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Minimum due");
    expect(what().getByRole("textbox", { name: "Minimum due" })).toHaveValue("");
    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Fixed amount");
    expect(what().getByLabelText("Fixed amount")).toHaveValue("250.00");
  });

  it("asks for no first amount once there is history", async () => {
    await editCard(cardForm({ history: true, values: { amount_from: "current_balance" } }));
    expect(what().queryByLabelText("Amount until there are past payments")).not.toBeInTheDocument();
    expect(what().queryByLabelText("Statement closes on day")).not.toBeInTheDocument();
  });

  it("carries a typed amount to a card payment by its size", async () => {
    const { user } = open(null);
    await user.type(await amountField(), "-75.00");
    await screen.findByRole("option", { name: "Transfer to Rewards Card" });
    await user.selectOptions(screen.getByLabelText("Category, or transfer to"), "[liabilities.rewards]");
    await screen.findByRole("option", { name: "Statement balance" });
    await user.selectOptions(what().getByRole("combobox", { name: "Amount" }), "Fixed amount");
    expect(what().getByLabelText("Fixed amount")).toHaveValue("75.00");
    expect(what().queryByText("Negative = money out")).not.toBeInTheDocument();
  });

  it("lists the next three payments, marks the estimates and says where each comes from", async () => {
    open(null);
    mockApi({ "POST /schedules/next-payments": ok({ payments: PAYMENTS }) });
    const list = within(await screen.findByRole("region", { name: "Next three payments" }));
    expect(list.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "Jan 28, 2027−$351.00Statement closed Jan 5",
      "Feb 28, 2027≈estimated −$376.2250.00 charged so far, plus 12.55 a day until Feb 5",
      "Mar 28, 2027—No estimate",
    ]);
  });

  it("keeps the last payments, dimmed, while the next ones load", async () => {
    const { user } = open({});
    let answer: (() => void) | undefined;
    mockApi({
      "POST /schedules/next-payments": (init) =>
        (init.body as { amount?: string }).amount === "-40.00"
          ? ok({ payments: [{ ...PAYMENTS[0], amount: "-40.0000", amount_source: "Fixed amount" }] })
          : new Promise((resolve) => {
              answer = () => resolve(ok({ payments: [{ ...PAYMENTS[0], amount: "-45.0000", amount_source: "Fixed amount" }] }));
            }),
    });
    const list = await screen.findByRole("region", { name: "Next payment" });
    await waitFor(() => expect(list).toHaveAttribute("aria-busy", "false"));
    const amount = await amountField();
    await user.clear(amount);
    await user.type(amount, "-45.00");
    expect(list).toHaveAttribute("aria-busy", "true");
    expect(list).toHaveTextContent("−$40.00");
    await waitFor(() => expect(answer).toBeDefined());
    answer?.();
    await waitFor(() => expect(list).toHaveTextContent("−$45.00"));
    expect(list).toHaveAttribute("aria-busy", "false");
  });

  it("says so when the amount's choices cannot be loaded", async () => {
    open(null, NO_ROWS, { "GET /schedules/amount-form": fail(500, "database is starting") });
    expect(await screen.findByText("Could not load the amount: database is starting")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
  });
});
