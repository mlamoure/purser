import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, type CallInit, fail, mockApi, ok } from "../../test/api";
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

function routes() {
  mockApi({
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

describe("ScheduleForm opens a stored amount as a person would type it (#1622)", () => {
  it("drops the trailing zeros the server stores, and keeps other decimals", () => {
    routes();
    const first = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing()} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(first.getByLabelText("Amount (negative = money out)")).toHaveValue("-40.00");
    first.unmount();
    const second = renderWithProviders(
      <ScheduleForm accounts={accounts} existing={existing({ amount: "-40.1250" })} onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(second.getByLabelText("Amount (negative = money out)")).toHaveValue("-40.125");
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

const savings = accountOut({ id: "a-2", name: "Savings", path: "assets.savings", type: "savings" });
const rewards = accountOut({
  id: "a-3", name: "Rewards Card", path: "liabilities.rewards", type: "credit_card", statement_close_day: 24,
});
const everyAccount = [...accounts, savings, rewards];

function open(over: Partial<ScheduleOut> | null = {}, preview: Preview | ((init: CallInit) => Preview) = NO_ROWS) {
  routes();
  mockApi({
    "GET /accounts": ok(everyAccount),
    "POST /schedules": ok(existing(), 201),
    [PREVIEW_ROUTE]: (init) => ok(typeof preview === "function" ? preview(init) : preview),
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
  it("draws the groups in order, with no Advanced panel", () => {
    open(null);
    expect(screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual([
      "What it is",
      "When it happens",
      "How Purser matches it to a transaction",
    ]);
    expect(screen.queryByRole("button", { name: "Advanced" })).not.toBeInTheDocument();
    expect(group("What it is").getByText("What the transaction is called once it is matched.")).toBeInTheDocument();
    expect(group("What it is").getByRole("button", { name: "Split…" })).toBeInTheDocument();
    for (const label of ["Repeats", "Day of month (1–28)", "Starts from", "Ends", "Date certainty"])
      expect(group("When it happens").getByLabelText(label)).toBeInTheDocument();
    expect(group("When it happens").getByLabelText("Enter automatically on the due date")).toBeChecked();
    for (const label of ["Bank text", "Amount", "Date"])
      expect(matching().getByLabelText(label)).toBeInTheDocument();
  });

  it("shows the custom rule's field where the choice is made", async () => {
    const { user } = open(null);
    await user.selectOptions(screen.getByLabelText("Repeats"), screen.getByRole("option", { name: "Custom rule" }));
    const rule = group("When it happens").getByLabelText("Rule (RFC 5545 RRULE)");
    expect(rule).toHaveValue("");
    expect(screen.getByText("Repeats by the rule you write.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Payee"), "Example Gym");
    expect(screen.getByText("Enter the repeat rule to save.")).toBeInTheDocument();
    await user.type(rule, "FREQ=DAILY;INTERVAL=10");
    expect(screen.getByText("Repeats every 10 days")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  });

  it("sizes a payment to a credit card, with no payee and no split", async () => {
    const { user } = open(null);
    await screen.findByRole("option", { name: "Transfer to Rewards Card" });
    await user.selectOptions(screen.getByLabelText("Category, or transfer to"), "[liabilities.rewards]");
    const what = group("What it is");
    expect(what.queryByLabelText("Payee")).not.toBeInTheDocument();
    expect(what.queryByRole("button", { name: "Split…" })).not.toBeInTheDocument();
    await user.selectOptions(what.getByLabelText("Card payment"), "statement_balance");
    expect(what.getByText("Sized from the statement that closes on day 24.")).toBeInTheDocument();
    expect(what.getByLabelText("Later payments")).toHaveValue("statement_average");
    expect(what.getByLabelText("Statements to average")).toHaveValue(6);
    // Sized from its statement, it is an estimate: any amount.
    expect(matching().getByLabelText("Amount")).toHaveValue("any");
    await user.selectOptions(what.getByLabelText("Amount"), "estimated");
    expect(within(what.getByLabelText("Estimate basis")).getAllByRole("option").at(-1)).toHaveTextContent(
      "Pay the other account's balance",
    );
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(created()).toMatchObject({
      counterparty_account: "liabilities.rewards",
      category: null,
      payment_amount: "statement_balance",
      later_estimate: "statement_average",
      later_window: 6,
      payee_match: "automatic",
      payee_match_texts: [],
    });
  });

  it("completes the payee from the schedule's account and leaves the category alone (#1591)", async () => {
    const { user } = open(null);
    mockApi({ "GET /payees": ok({ items: [{ payee: "Example Gym", count: 4, last_used: "2026-11-02", category: "expenses.fitness" }] }) });
    const category = screen.getByLabelText("Category, or transfer to");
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
    for (const untouched of ["rrule", "ends_on", "once", "lines", "payee_match_text", "add_payee_match_text"])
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
    const { amount_match, amount } = init.body as { amount_match: string; amount: string | null };
    if (amount === null) return range(null, null, null);
    if (amount_match === "any") return range(null, null);
    return amount_match === "within" ? range("-107.5000", "-64.5000") : range("-86.0000", "-86.0000");
  };

  it("says what a fixed amount matches", async () => {
    const { user } = open(null, byMode);
    await waitFor(() => expect(result()).toHaveTextContent("Enter the amount above."));
    await user.type(screen.getByLabelText("Amount (negative = money out)"), "-86.00");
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
    await user.selectOptions(group("What it is").getByLabelText("Amount"), "estimated");
    expect(matching().getByLabelText("Amount")).toHaveValue("any");
    await user.type(screen.getByLabelText("Fallback amount"), "-86.00");
    await user.selectOptions(matching().getByLabelText("Amount"), "exact");
    await waitFor(() => expect(result()).toHaveTextContent("Matches the estimate only, now −$86.00"));
    await user.selectOptions(matching().getByLabelText("Amount"), "within");
    await user.type(screen.getByLabelText("Give or take, as an amount"), "21.50");
    await waitFor(() => expect(result()).toHaveTextContent("Around the estimate, now −$107.50 to −$64.50"));
    await user.selectOptions(group("What it is").getByLabelText("Amount"), "fixed");
    expect(matching().getByLabelText("Amount")).toHaveValue("exact");
  });

  it("asks with no amount while what is typed is not one yet", async () => {
    const { user } = open(null, byMode);
    await user.type(screen.getByLabelText("Amount (negative = money out)"), "-");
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
    await user.selectOptions(screen.getByLabelText("Repeats"), "once");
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
