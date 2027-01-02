import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { overrideBody } from "../lib/utils";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { billForm } from "../test/amountForm";
import { shownText, spokenText } from "../test/a11y";
import { brief, tagOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { rowAction, rowMenuButton, rowMenuItems } from "../test/rowMenu";
import { closeTip, focusTip, hoverTip } from "../test/tooltip";
import Schedules, { cadenceLabel, InstancesPanel } from "./Schedules";

type ScheduleDetail = components["schemas"]["ScheduleDetail"];
type InstanceOut = components["schemas"]["InstanceOut"];

const instance = (over: Partial<InstanceOut> = {}): InstanceOut => ({
  transaction_id: "tx-1",
  status: "expected",
  date: "2026-11-05",
  occurrence_date: "2026-11-05",
  amount: "-340.0000",
  pinned: false,
  overdue: false,
  basis: "counterparty_balance",
  ...over,
});

// A card payment from checking: a transfer schedule whose instances carry two legs.
const schedule = (instances: InstanceOut[]): ScheduleDetail => ({
  id: "s-1",
  name: "Card payment",
  account_id: "a-1",
  counterparty_account_id: "a-2",
  category_path: null,
  rrule: "FREQ=MONTHLY;BYMONTHDAY=5",
  dtstart: "2026-10-05",
  once: false,
  ends_on: null,
  date_type: "fixed",
  amount_type: "estimated",
  amount: null,
  estimate_basis: "counterparty_balance",
  amount_from: "current_balance",
  estimate_from: null,
  estimate_count: null,
  statement_close_day: null,
  currency: "USD",
  next_due: "2026-11-05",
  next_due_estimated: false,
  next_amount_estimated: false,
  autopost_policy: "wait_for_match",
  timing_varies: false,
  amount_match: "exact",
  match_days: 3,
  payee_match: "automatic",
  on_difference: "line",
  lines: [],
  source: "manual",
  status: "active",
  ended_at: null,
  instances,
});

async function openOverride() {
  const view = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" />);
  const row = (await screen.findAllByText("Nov 5, 2026"))[0].closest("tr")!;
  await rowAction(view.user, row, "Override…");
  return { ...view, row };
}

it("shows the proposed-match notice on the occurrence that stays planned after Enter", async () => {
  mockApi({
    "GET /schedules/{schedule_id}": ok(schedule([
      instance(),
      instance({ transaction_id: "tx-2", date: "2026-12-05", occurrence_date: "2026-12-05" }),
    ])),
    "POST /expected/{transaction_id}/enter": ok({ transaction_id: "tx-1", status: "expected", date: "2026-11-05" }),
  });
  const { user } = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" />);
  const occurrence = (await screen.findAllByText("Nov 5, 2026"))[0].closest("tr")!;
  await rowAction(user, occurrence, "Enter");

  expect(await within(occurrence).findByRole("status")).toHaveTextContent("Waiting for review of the proposed match.");
  const other = screen.getAllByText("Dec 5, 2026")[0].closest("tr")!;
  expect(within(other).queryByRole("status")).not.toBeInTheDocument();
});

it("shows an agent's note beside the changed date and clears it on reset", async () => {
  let changed = true;
  mockApi({
    "GET /schedules/{schedule_id}": () => ok(schedule([
      changed ? instance({ date: "2026-11-07", pinned: true, change_note: "Order confirmed Nov 7" }) : instance(),
    ])),
    "POST /transactions/{tx_id}/reset-instance": () => {
      changed = false;
      return ok({});
    },
  });
  const { user } = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Example Supply" />);
  const note = await screen.findByText("Order confirmed Nov 7");
  const row = note.closest("tr")!;
  expect(within(row).getByText("Nov 7, 2026")).toBeInTheDocument();
  await rowAction(user, row, "Reset");
  await waitFor(() => expect(screen.queryByText("Order confirmed Nov 7")).not.toBeInTheDocument());
});

describe("InstancesPanel override (#350)", () => {
  it("sends only the date when only the date changed", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(schedule([instance()])),
      "PATCH /transactions/{tx_id}": ok({}),
    });
    const { user, row } = await openOverride();
    const dateInput = row.querySelector<HTMLInputElement>('input[type="date"]')!;
    await user.clear(dateInput);
    await user.type(dateInput, "2026-11-03");
    await user.click(within(row).getByRole("button", { name: "Save" }));

    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-1" } },
      body: { date: "2026-11-03" },
    });
  });

  it("sends only the amount when only the amount changed", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(schedule([instance()])),
      "PATCH /transactions/{tx_id}": ok({}),
    });
    const { user, row } = await openOverride();
    const amountInput = within(row).getByPlaceholderText("amount");
    await user.clear(amountInput);
    await user.type(amountInput, "-8347.00");
    await user.click(within(row).getByRole("button", { name: "Save" }));

    expect(apiMock.PATCH).toHaveBeenCalledWith("/transactions/{tx_id}", {
      params: { path: { tx_id: "tx-1" } },
      body: { amount: "-8347.00" },
    });
  });

  it("makes no edit — so pins nothing — when nothing changed", async () => {
    mockApi({ "GET /schedules/{schedule_id}": ok(schedule([instance()])) });
    const { user, row } = await openOverride();
    await user.click(within(row).getByRole("button", { name: "Save" }));

    expect(apiMock.PATCH).not.toHaveBeenCalled();
    // The form closes and the ⋯ button takes focus back (#1498).
    await waitFor(() => expect(rowMenuButton(row)).toHaveFocus());
  });
});

describe("overrideBody", () => {
  it("compares as typed and drops blanks", () => {
    const original = { amount: "-340.0000", date: "2026-11-05" };
    expect(overrideBody(original, { amount: "-340.0000", date: "2026-11-05" })).toEqual({});
    expect(overrideBody(original, { amount: " -350.00 ", date: "2026-11-05" })).toEqual({ amount: "-350.00" });
    expect(overrideBody(original, { amount: "", date: "" })).toEqual({});
    expect(overrideBody({ amount: null, date: "2026-11-05" }, { amount: "-1", date: "2026-11-06" })).toEqual({
      amount: "-1",
      date: "2026-11-06",
    });
  });
});

describe("InstancesPanel reset (#353)", () => {
  it("offers Reset on pinned rows only and posts it", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(
        schedule([
          instance({ transaction_id: "tx-pinned", date: "2026-11-03", pinned: true }),
          instance({ transaction_id: "tx-free", date: "2026-12-05", occurrence_date: "2026-12-05" }),
        ]),
      ),
      "POST /transactions/{tx_id}/reset-instance": ok({}),
    });
    const { user } = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" />);
    const pinnedRow = (await screen.findByText("Nov 3, 2026")).closest("tr")!;
    const freeRow = screen.getAllByText("Dec 5, 2026")[0].closest("tr")!;
    expect(await rowMenuItems(user, freeRow)).toEqual(["Enter", "Override…", "Update evidence…", "Skip"]);

    await rowAction(user, pinnedRow, "Reset");
    expect(apiMock.POST).toHaveBeenCalledWith("/transactions/{tx_id}/reset-instance", {
      params: { path: { tx_id: "tx-pinned" } },
    });
  });
});

describe("InstancesPanel card statement (#351)", () => {
  it("records a statement balance on a card payment and shows its basis", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(
        schedule([
          instance(),
          instance({
            transaction_id: "tx-stated",
            date: "2026-12-05",
            occurrence_date: "2026-12-05",
            amount: "-8347.0000",
            pinned: true,
            basis: "statement",
            statement_balance: "8347.0000",
            statement_date: "2026-11-22",
            statement_source: "agent",
          }),
        ]),
      ),
      "POST /schedules/statement-balance": ok({}),
    });
    const { user } = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" cardPayment />);
    const row = (await screen.findAllByText("Nov 5, 2026"))[0].closest("tr")!;
    const stated = screen.getAllByText("Dec 5, 2026")[0].closest("tr")!;
    expect(within(stated).getByText("statement · closed Nov 22, 2026")).toBeInTheDocument();
    expect(within(stated).queryByText("pinned")).not.toBeInTheDocument();

    await rowAction(user, row, "Statement…");
    // The form takes focus (#1498).
    expect(within(row).getByLabelText("Statement balance (as printed)")).toHaveFocus();
    await user.type(within(row).getByLabelText("Statement balance (as printed)"), "8347.00");
    await user.type(within(row).getByLabelText("Statement closing date"), "2026-10-22");
    await user.click(within(row).getByRole("button", { name: "Save" }));

    expect(apiMock.POST).toHaveBeenCalledWith("/schedules/statement-balance", {
      body: { transaction_id: "tx-1", statement_balance: "8347.00", statement_date: "2026-10-22" },
    });
  });

  it("offers Statement only on a card payment", async () => {
    mockApi({ "GET /schedules/{schedule_id}": ok(schedule([instance()])) });
    const { user } = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" />);
    const row = (await screen.findAllByText("Nov 5, 2026"))[0].closest("tr")!;
    expect(await rowMenuItems(user, row)).toEqual(["Enter", "Override…", "Update evidence…", "Skip"]);
  });
});

describe("Occurrence marks (#1901)", () => {
  const certainty = (amount: boolean, date: boolean): InstanceOut["certainty"] => ({
    status: amount || date ? "estimated" : "confirmed", amount_estimated: amount, date_estimated: date,
    amount: { state: amount ? "estimated" : "confirmed", value: "-340.00", source: "last", as_of: "2026-11-01" },
    date: { state: date ? "estimated" : "confirmed", value: "2026-11-05", source: "recurrence_rule", as_of: "2026-11-01" },
  });

  it("puts ≈ on an estimated amount and around on an estimated date, with no pill", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(schedule([
        instance({ certainty: certainty(true, true) }),
        instance({ transaction_id: "tx-2", date: "2026-12-05", occurrence_date: "2026-12-05", certainty: certainty(false, false) }),
      ])),
    });
    renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" />);
    const estimated = (await screen.findByText("around Nov 5, 2026")).closest("tr")!;
    expect(shownText(estimated)).toContain("≈ −$340.00");
    expect(spokenText(estimated)).toContain("estimated −$340.00");
    const known = within(estimated.parentElement!).getAllByRole("row").at(-1)!;
    expect(shownText(known)).toContain("Dec 5, 2026");
    expect(known.textContent).not.toMatch(/≈|around/);
    expect(screen.queryByText(/^Estimate$|Confirmed upcoming|amount estimated/)).toBeNull();
  });

  it("says around on a next due date the server calls an estimate", async () => {
    mockApi(pageRoutes([listed({ timing_varies: true, next_due_estimated: true })]));
    renderWithProviders(<Schedules />);
    const checking = await screen.findByRole("region", { name: "Checking" });
    const cells = within(within(checking).getByRole("table")).getAllByRole("cell").map((c) => c.textContent);
    expect(cells).toContainEqual(expect.stringMatching(/^around Nov 5, 2026/));
    expect(within(checking).getByText(/next around Nov 5, 2026/)).toBeInTheDocument();
    expect(within(checking).getByText(/next due around Nov 5, 2026/)).toBeInTheDocument();
  });
});

describe("InstancesPanel ⋯ menu (#1498)", () => {
  it("opens Update evidence under the row with focus in it, the certainty staying on the row", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(schedule([instance()])),
      "PATCH /schedules/instances/{transaction_id}/certainty": ok({}),
    });
    const { user } = renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" />);
    const row = (await screen.findAllByText("Nov 5, 2026"))[0].closest("tr")!;
    // No disclosure in the row: the action is the menu's.
    expect(within(row).queryByText("Update evidence")).toBeNull();
    await rowAction(user, row, "Update evidence…");
    const dimension = await screen.findByLabelText("Evidence dimension");
    // Under the row, not in it.
    expect(row).not.toContainElement(dimension);
    expect(row.nextElementSibling).toContainElement(dimension);
    await waitFor(() => expect(dimension).toHaveFocus());
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Evidence dimension")).toBeNull();
    await waitFor(() => expect(rowMenuButton(row)).toHaveFocus());

    await rowAction(user, row, "Update evidence…");
    await user.type(screen.getByLabelText("Evidence as of"), "2026-11-01");
    await user.type(screen.getByLabelText("Evidence note"), "Invoice received");
    await user.click(screen.getByRole("button", { name: "Save evidence" }));
    await waitFor(() =>
      expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/instances/{transaction_id}/certainty", {
        params: { path: { transaction_id: "tx-1" } },
        body: { amount: { state: "estimated", source: "user", as_of: "2026-11-01", note: "Invoice received" } },
      }),
    );
    await waitFor(() => expect(screen.queryByLabelText("Evidence dimension")).toBeNull());
  });
});

describe("Schedules page — suggestions awaiting a decision (#386)", () => {
  it("counts every open suggestion, not one capped inbox page", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /categories": ok([]),
      "GET /schedules": ok([]),
      "GET /suggestions/counts": ok({
        total: 31,
        match: 0,
        schedule: 30,
        transfer_pair: 1,
      }),
    });

    renderWithProviders(<Schedules />);

    expect(await screen.findByText(/31 suggestions await a decision/)).toBeInTheDocument();
    // Suggestions are decided on the Needs attention page, not the Overview.
    expect(screen.getByRole("link", { name: "Needs attention" })).toHaveAttribute("href", "/needs-attention");
    const paths = apiMock.GET.mock.calls.map(([path]) => path);
    expect(paths).not.toContain("/suggestions");
  });
});

/* -------------------------------------------------------------------------
 * The page (#535, #1144): grouped by account; payee + memo in the form
 * (#534), never the memo in the overview (#1186)
 * ----------------------------------------------------------------------- */

const acct = (id: string, name: string, path: string, type = "checking", favorite_at: string | null = null) => ({
  id,
  name,
  path,
  type,
  currency: "USD",
  favorite_at,
  is_virtual: false,
  closed_at: null,
});

// The next payment has the schedule's own amount unless a test says otherwise.
const listed = (over: Partial<ScheduleDetail>): ScheduleDetail => ({
  ...schedule([]),
  next_amount: over.amount,
  next_amount_estimated: over.amount != null && over.amount_type === "estimated",
  ...over,
});

const NO_PREVIEW: components["schemas"]["MatchPreview"] = {
  rows: [], scanned: 0, matched: 0, expected_amount: null, expected_basis: null,
  amount_low: null, amount_high: null, transfer_text: null,
};
const pageRoutes = (schedules: ScheduleDetail[]) => ({
  "POST /schedules/match-preview": ok(NO_PREVIEW),
  "GET /schedules/amount-form": ok(billForm({ values: { amount: "-40.0000" } })),
  "POST /schedules/next-payments": ok({ payments: [] }),
  "GET /accounts": ok([
    acct("a-1", "Checking", "assets.checking"),
    acct("a-2", "Example Card", "liabilities.card", "credit_card"),
  ]),
  "GET /schedules": ok(schedules),
  "GET /suggestions/counts": ok({ total: 0, match: 0, schedule: 0, transfer_pair: 0 }),
  "GET /categories": ok([{ path: "expenses.fitness", name: "Fitness" }]),
});

describe("Scheduled transactions page (#535, #1899)", () => {
  it("lists a transfer once, under the account it is paid from (#1899)", async () => {
    mockApi(
      pageRoutes([
        listed({ amount_type: "fixed", amount: "-250.0000", estimate_basis: null, memo: "Autopay" }),
        listed({
          id: "s-2",
          name: "Acme Gym",
          payee: "Acme Gym",
          memo: null,
          counterparty_account_id: null,
          category_path: "expenses.fitness",
          amount_type: "fixed",
          amount: "-60.0000",
          estimate_basis: null,
        }),
        listed({
          id: "s-3",
          account_id: "a-2",
          name: "Stream One",
          payee: "Stream One",
          memo: null,
          counterparty_account_id: null,
          category_path: "expenses.fitness",
          amount_type: "fixed",
          amount: "-12.0000",
          estimate_basis: null,
        }),
      ]),
    );
    renderWithProviders(<Schedules />);

    expect(await screen.findByRole("heading", { name: "Bills & income" })).toBeInTheDocument();
    // Scoped to the desktop table: the phone list renders the same rows.
    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    const card = within(screen.getByRole("region", { name: "Example Card" })).getByRole("table");
    expect(within(checking).getByText("Transfer to Example Card")).toBeInTheDocument();
    expect(within(checking).getByText("Acme Gym")).toBeInTheDocument();
    // The category by name, never its path (#541).
    expect(within(checking).getByText("Fitness")).toBeInTheDocument();
    expect(within(checking).queryByText("expenses.fitness")).not.toBeInTheDocument();
    expect(within(checking).getByText("-$250.00")).toBeInTheDocument();
    // The card keeps its own schedule; the payment arriving is not repeated under it.
    expect(within(card).getByText("Stream One")).toBeInTheDocument();
    expect(within(card).getAllByRole("row")).toHaveLength(2);
    expect(screen.queryByText(/Transfer from/)).not.toBeInTheDocument();
    expect(screen.getAllByText("Transfer to Example Card")).toHaveLength(2); // the table and the phone list
    // The memo is the form's: no Memo column, and its text nowhere (#1186).
    expect(within(checking).getAllByRole("columnheader").map((th) => th.textContent)).toEqual([
      "Payee or account",
      "Category",
      "Repeats",
      "Amount",
      "Next due",
      "Status",
      "Actions",
    ]);
    expect(screen.queryByText(/Autopay/)).not.toBeInTheDocument();
  });

  it("shows a schedule's tags under its category, and each upcoming payment's own (#1728)", async () => {
    const [lake, work] = [brief(tagOut("Lake house")), brief(tagOut("Work"))];
    const bill = listed({
      payee: "Acme Gym", counterparty_account_id: null, category_path: "expenses.fitness",
      amount_type: "fixed", amount: "-60.0000", estimate_basis: null, tags: [lake],
    });
    mockApi({
      ...pageRoutes([bill]),
      "GET /tags": ok([tagOut("Lake house"), tagOut("Work")]),
      "GET /schedules/{schedule_id}": ok({
        ...schedule([
          instance({ tags: [lake] }),
          instance({ transaction_id: "tx-2", date: "2026-12-05", occurrence_date: "2026-12-05", tags: [lake, work] }),
        ]),
      }),
    });
    const { user } = renderWithProviders(<Schedules />);
    const region = within(await screen.findByRole("region", { name: "Checking" }));
    // In the table and in the phone list.
    const links = region.getAllByRole("link", { name: "Lake house" });
    expect(links.map((l) => l.getAttribute("href"))).toEqual(Array(2).fill("/transactions?tag=id-lake-house"));
    const table = region.getByRole("table");
    expect(within(table).getByRole("cell", { name: /Fitness/ })).toHaveTextContent("FitnessLake house");
    await rowAction(user, table, "Show occurrences");
    const next = (await within(table).findAllByText("Dec 5, 2026"))[0].closest("tr")!;
    expect(within(next).getAllByRole("link").map((l) => l.textContent)).toEqual(["Lake house", "Work"]);
  });

  it("names a schedule with no payee by its category, else its account, never its memo (#1186)", async () => {
    mockApi(
      pageRoutes([
        // The server's `name` is the memo when the schedule has one.
        listed({
          id: "s-2",
          name: "Family plan",
          payee: null,
          memo: "Family plan",
          counterparty_account_id: null,
          category_path: "expenses.fitness",
          amount_type: "fixed",
          amount: "-60.0000",
          estimate_basis: null,
        }),
        listed({
          id: "s-3",
          name: "Odds and ends",
          payee: null,
          memo: "Odds and ends",
          counterparty_account_id: null,
          category_path: null,
          amount_type: "fixed",
          amount: "-15.0000",
          estimate_basis: null,
        }),
      ]),
    );
    renderWithProviders(<Schedules />);

    const region = await screen.findByRole("region", { name: "Checking" });
    const table = within(region).getByRole("table");
    await within(table).findByRole("button", { name: "Fitness" });
    expect(within(table).getByRole("button", { name: "Checking" })).toBeInTheDocument();
    // The phone list names them the same way.
    const items = within(region).getAllByRole("listitem");
    expect(within(items[0]).getByRole("button", { name: "Fitness" })).toBeInTheDocument();
    expect(within(items[1]).getByRole("button", { name: "Checking" })).toBeInTheDocument();
    expect(screen.queryByText(/Family plan|Odds and ends/)).not.toBeInTheDocument();
  });

  it("names an occurrence's menu as its schedule's row, never by the memo (#1609)", async () => {
    const plan = {
      id: "s-2",
      name: "Family plan",
      payee: null,
      memo: "Family plan",
      counterparty_account_id: null,
      category_path: "expenses.fitness",
      amount_type: "fixed" as const,
      amount: "-60.0000",
      estimate_basis: null,
    };
    mockApi({
      ...pageRoutes([listed(plan)]),
      "GET /schedules/{schedule_id}": ok({ ...schedule([instance()]), ...plan }),
    });
    const { user } = renderWithProviders(<Schedules />);
    const region = await screen.findByRole("region", { name: "Checking" });
    const table = within(region).getByRole("table");
    const name = await within(table).findByRole("button", { name: "Fitness" });
    await rowAction(user, name.closest("tr")!, "Show occurrences");
    expect(
      await within(table).findByRole("button", { name: "More actions for Fitness, Nov 5, 2026" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Family plan/ })).not.toBeInTheDocument();

    // Its form is named the same, whether opened from the row or from a link.
    await user.click(name);
    expect(await screen.findByText("Edit Fitness")).toBeInTheDocument();
    expect(screen.queryByText("Edit Family plan")).not.toBeInTheDocument();
  });

  it("lists a transfer that brings money in under the account the money leaves (#1899)", async () => {
    mockApi(
      pageRoutes([
        // Set up on the card as money in: the form calls it "Transfer from Checking".
        listed({
          account_id: "a-2",
          counterparty_account_id: "a-1",
          amount_type: "fixed",
          amount: "250.0000",
          estimate_basis: null,
          memo: null,
        }),
        // With no amount to show it stays under its own account, and says why.
        listed({
          id: "s-2",
          account_id: "a-2",
          counterparty_account_id: "a-1",
          amount_type: "estimated",
          amount: null,
          next_amount: null,
          next_amount_source: "Example reason",
          estimate_basis: null,
          memo: null,
        }),
      ]),
    );
    const { user } = renderWithProviders(<Schedules />, { route: "/schedules?edit=s-1" });

    // The form opened from a link is named as the row.
    expect(await screen.findByText("Edit Transfer to Example Card")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    expect(within(checking).getAllByRole("row")).toHaveLength(2);
    expect(within(checking).getByRole("button", { name: "Transfer to Example Card" })).toBeInTheDocument();
    expect(within(checking).getByText("-$250.00")).toBeInTheDocument();
    const card = within(screen.getByRole("region", { name: "Example Card" })).getByRole("table");
    expect(within(card).getAllByRole("row")).toHaveLength(2);
    expect(within(card).getByRole("button", { name: "Transfer to Checking" })).toBeInTheDocument();
    expect(await focusTip(within(card).getByText("—"))).toHaveTextContent("Example reason");
    await closeTip();
    expect(screen.queryByText(/Transfer from/)).not.toBeInTheDocument();
  });

  it("names a transfer's form as its row, from a link or from the row (#1609)", async () => {
    mockApi(pageRoutes([listed({ name: "Example memo", payee: null, memo: "Example memo" })]));
    const { user } = renderWithProviders(<Schedules />, { route: "/schedules?edit=s-1" });
    expect(await screen.findByText("Edit Transfer to Example Card")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText("Edit Transfer to Example Card")).not.toBeInTheDocument();
    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    await user.click(within(checking).getByRole("button", { name: "Transfer to Example Card" }));
    expect(await screen.findByText("Edit Transfer to Example Card")).toBeInTheDocument();
  });

  it("opens the editor from a row's name, and the occurrences from their own button (#1186)", async () => {
    mockApi({
      ...pageRoutes([
        listed({
          id: "s-2",
          name: "Family plan",
          payee: "Acme Gym",
          memo: "Family plan",
          counterparty_account_id: null,
          category_path: "expenses.fitness",
          amount_type: "fixed",
          amount: "-60.0000",
          estimate_basis: null,
        }),
      ]),
      "GET /schedules/{schedule_id}": ok({ ...schedule([instance()]), id: "s-2" }),
    });
    const { user } = renderWithProviders(<Schedules />);
    const region = await screen.findByRole("region", { name: "Checking" });

    for (const scope of [within(region).getByRole("table"), within(region).getByRole("listitem")]) {
      // The occurrences: closed until asked for, the first item of the
      // row's ⋯ menu, which the keyboard opens (#1498).
      const more = within(scope).getByRole("button", { name: "More actions for Acme Gym" });
      more.focus();
      await user.keyboard("{Enter}");
      expect((await screen.findAllByRole("menuitem")).map((i) => i.textContent)).toEqual([
        "Show occurrences",
        "Edit…",
        "Pause",
        "End…",
      ]);
      await user.keyboard("{Enter}");
      expect(
        await within(scope).findByRole("button", { name: /^More actions for .*, Nov 5, 2026$/ }),
      ).toBeInTheDocument();
      await user.click(more);
      await user.click(await screen.findByRole("menuitem", { name: "Hide occurrences" }));
      expect(
        within(scope).queryByRole("button", { name: /^More actions for .*, Nov 5, 2026$/ }),
      ).not.toBeInTheDocument();

      // The name opens the form, where the memo is still edited.
      const name = within(scope).getByRole("button", { name: "Acme Gym" });
      expect(name).not.toHaveAttribute("aria-expanded");
      await user.click(name);
      expect(screen.getByLabelText("Payee")).toHaveValue("Acme Gym");
      expect(screen.getByLabelText("Memo")).toHaveValue("Family plan");
      await user.click(screen.getByRole("button", { name: "Cancel" }));
      expect(screen.queryByLabelText("Memo")).not.toBeInTheDocument();
    }
  });

  it("opens a schedule's form from a late bill's Edit schedule link (?edit=), a paused one too (#1188)", async () => {
    const paused = listed({
      id: "s-9",
      name: "Acme Gym",
      payee: "Acme Gym",
      memo: null,
      counterparty_account_id: null,
      category_path: "expenses.fitness",
      amount_type: "fixed",
      amount: "-60.0000",
      estimate_basis: null,
      status: "paused",
    });
    mockApi(pageRoutes([paused]));
    const { user } = renderWithProviders(<Schedules />, { route: "/schedules?edit=s-9" });
    expect(await screen.findByLabelText("Payee")).toHaveValue("Acme Gym");
    // Every status is read, so a paused schedule is found.
    expect(apiMock.GET).toHaveBeenCalledWith("/schedules", { params: { query: {} } });
    expect(screen.getByLabelText("Show status")).toHaveValue("all");
    // Closed, it stays closed: the parameter was used once.
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Payee")).not.toBeInTheDocument();
  });

  it("opens no form for an ended schedule or one that is not listed (?edit=)", async () => {
    mockApi(pageRoutes([listed({ id: "s-8", status: "ended", ended_at: "2026-11-01T00:00:00Z" })]));
    const first = renderWithProviders(<Schedules />, { route: "/schedules?edit=s-8" });
    await screen.findByRole("region", { name: "Checking" });
    expect(screen.queryByLabelText("Payee")).not.toBeInTheDocument();
    first.unmount();
    renderWithProviders(<Schedules />, { route: "/schedules?edit=s-unknown" });
    await screen.findByRole("region", { name: "Checking" });
    expect(screen.queryByLabelText("Payee")).not.toBeInTheDocument();
  });

  it("names an ended schedule in plain text: it is not edited", async () => {
    mockApi(
      pageRoutes([
        listed({
          id: "s-2",
          payee: "Acme Gym",
          counterparty_account_id: null,
          category_path: "expenses.fitness",
          amount_type: "fixed",
          amount: "-60.0000",
          estimate_basis: null,
          status: "ended",
        }),
      ]),
    );
    const { user } = renderWithProviders(<Schedules />);
    const table = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    expect(within(table).getByText("Acme Gym")).toBeInTheDocument();
    expect(within(table).queryByRole("button", { name: "Acme Gym" })).not.toBeInTheDocument();
    expect(await rowMenuItems(user, table)).toEqual(["Show occurrences"]);
  });

  it("renders a stacked list for phones beside the table", async () => {
    mockApi(pageRoutes([listed({ amount_type: "fixed", amount: "-250.0000", estimate_basis: null, memo: "Autopay" })]));
    renderWithProviders(<Schedules />);
    const checking = await screen.findByRole("region", { name: "Checking" });
    const item = within(checking).getByRole("listitem");
    expect(within(item).getByText("Transfer to Example Card")).toBeInTheDocument();
    expect(within(item).getByText("-$250.00")).toBeInTheDocument();
    // Its second line is the cadence and the next date, without the memo (#1186).
    expect(within(item).getByText(/^monthly on the 5/)).toBeInTheDocument();
    expect(within(item).queryByText(/Autopay/)).not.toBeInTheDocument();
  });

  it("lists the accounts in the sidebar's order, not by name (#1897)", async () => {
    const bill = (id: string, account_id: string, payee: string, next_due: string) =>
      listed({
        id,
        account_id,
        name: payee,
        payee,
        memo: null,
        counterparty_account_id: null,
        category_path: "expenses.fitness",
        amount_type: "fixed",
        amount: "-10.0000",
        estimate_basis: null,
        next_due,
      });
    mockApi({
      ...pageRoutes([
        bill("s-1", "c-1", "Stream One", "2026-09-10"),
        bill("s-2", "c-2", "Stream Two", "2026-09-11"),
        bill("s-3", "l-1", "Extra Principal", "2026-09-12"),
        bill("s-4", "b-1", "Water", "2026-09-20"),
        bill("s-5", "b-1", "Power", "2026-09-05"),
        bill("s-6", "b-2", "Rent", "2026-09-01"),
      ]),
      // As the server returns them: by name. A card and a loan sort before the bank accounts.
      "GET /accounts": ok([
        acct("c-1", "Alpha Card", "liabilities.alpha", "credit_card"),
        acct("l-1", "Auto Loan", "liabilities.auto", "loan"),
        acct("b-2", "Savings", "assets.savings", "savings"),
        acct("c-2", "Zest Card", "liabilities.zest", "credit_card", "2026-01-01T00:00:00Z"),
        acct("b-1", "Zeta Checking", "assets.zeta", "checking"),
      ]),
    });
    renderWithProviders(<Schedules />);

    await screen.findByRole("region", { name: "Zeta Checking" });
    // Banking, then credit cards with the favorite first, then loans.
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
      "Savings",
      "Zeta Checking",
      "Zest Card",
      "Alpha Card",
      "Auto Loan",
    ]);
    // Inside an account the rows stay by next due.
    const checking = within(screen.getByRole("region", { name: "Zeta Checking" })).getByRole("table");
    const names = within(checking)
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("cell")[0].textContent);
    expect(names).toEqual(["Power", "Water"]);
  });

  it("draws no chart and links each account group to its forecast (#1144)", async () => {
    mockApi(pageRoutes([listed({ amount_type: "fixed", amount: "-250.0000", estimate_basis: null })]));
    renderWithProviders(<Schedules />);

    const checking = await screen.findByRole("region", { name: "Checking" });
    expect(within(checking).getByRole("link", { name: "View forecast for Checking" })).toHaveAttribute(
      "href",
      "/accounts/a-1?forecast=30",
    );
    // An account whose only schedule is a payment arriving has no section (#1899).
    expect(screen.queryByRole("region", { name: "Example Card" })).not.toBeInTheDocument();
    // The forecast moved to the account page: no chart, no account picker, no forecast read.
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Forecast account" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Account forecast" })).not.toBeInTheDocument();
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/forecast")).toBe(false);
  });

  it("creates with payee and memo, never a name", async () => {
    mockApi({ ...pageRoutes([]), "POST /schedules": ok({}, 201) });
    const { user } = renderWithProviders(<Schedules />);

    await user.click(await screen.findByRole("button", { name: "New scheduled transaction" }));
    const create = await screen.findByRole("button", { name: "Create" });
    expect(create).toBeDisabled();
    expect(screen.getByText("Enter a payee (or a memo) to save.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Payee"), "Acme Gym");
    await user.type(screen.getByLabelText("Memo"), "Family plan");
    const amount = await screen.findByLabelText("Fixed amount");
    await user.clear(amount);
    await user.type(amount, "-60.00");
    await user.click(create);

    const post = apiMock.POST.mock.calls.find(([path]) => path === "/schedules");
    const body = (post?.[1] as { body: Record<string, unknown> }).body;
    expect(body).toMatchObject({ payee: "Acme Gym", memo: "Family plan", account: "assets.checking" });
    expect(body).not.toHaveProperty("name");
  });

  it("edits a schedule's existing payee and clears its memo", async () => {
    mockApi({
      ...pageRoutes([
        listed({
          id: "s-2",
          name: "Family plan",
          payee: "Acme Gym",
          memo: "Family plan",
          counterparty_account_id: null,
          category_path: "expenses.fitness",
          amount_type: "fixed",
          amount: "-60.0000",
          estimate_basis: null,
        }),
      ]),
      "PATCH /schedules/{schedule_id}": ok(listed({})),
    });
    const { user } = renderWithProviders(<Schedules />);

    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    await rowAction(user, checking, "Edit…");
    expect(screen.getByLabelText("Payee")).toHaveValue("Acme Gym");
    await user.clear(screen.getByLabelText("Memo"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    const patch = apiMock.PATCH.mock.calls.find(([path]) => path === "/schedules/{schedule_id}");
    expect((patch?.[1] as { body: Record<string, unknown> }).body).toMatchObject({
      payee: "Acme Gym",
      memo: "",
    });
  });
});

describe("How a schedule matches (#705, #1047, #1622)", () => {
  const matching = () => within(screen.getByRole("region", { name: "How Purser matches it to a transaction" }));

  it("sets a tolerance the bank transaction may differ by, and needs one to save", async () => {
    mockApi({
      ...pageRoutes([listed({ amount_type: "estimated", amount: null })]),
      "PATCH /schedules/{schedule_id}": ok(listed({})),
    });
    const { user } = renderWithProviders(<Schedules />);

    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    await rowAction(user, checking, "Edit…");
    const when = matching().getByLabelText("Amount");
    expect(when).toHaveValue("exact");
    expect(matching().getByLabelText("Date")).toHaveValue(3);
    await user.selectOptions(when, "within");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByText("Enter an amount or a percent to save.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Give or take, as a percent"), "2");
    await user.clear(matching().getByLabelText("Date"));
    await user.type(matching().getByLabelText("Date"), "1");
    await user.click(screen.getByRole("button", { name: "Save" }));

    const patch = apiMock.PATCH.mock.calls.find(([path]) => path === "/schedules/{schedule_id}");
    const body = (patch?.[1] as { body: Record<string, unknown> }).body;
    expect(body).toMatchObject({
      amount_match: "within",
      within_amount: null,
      within_percent: "2",
      match_days: 1,
    });
    expect(body.autopost_policy).toBe("wait_for_match");
  });

  it("shows a schedule's rule when editing it", async () => {
    mockApi(pageRoutes([listed({ amount_type: "estimated", amount: null, amount_match: "any", match_days: 2 })]));
    const { user } = renderWithProviders(<Schedules />);
    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    await rowAction(user, checking, "Edit…");
    expect(matching().getByLabelText("Amount")).toHaveValue("any");
    expect(matching().getByLabelText("Date")).toHaveValue(2);
  });

  it("shows the amount option on a fixed-amount schedule too (decision 197)", async () => {
    mockApi(pageRoutes([listed({ amount_type: "fixed", amount: "-250.0000", estimate_basis: null })]));
    const { user } = renderWithProviders(<Schedules />);
    const checking = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    await rowAction(user, checking, "Edit…");
    expect(matching().getByLabelText("Amount")).toHaveValue("exact");
    expect(matching().getByLabelText("Date")).toBeInTheDocument();
    expect(screen.queryByLabelText("If the amount changes")).not.toBeInTheDocument();
  });

  it("proposes the kind's option when the amount's kind is switched", async () => {
    mockApi({ ...pageRoutes([]), "POST /schedules": ok({}, 201) });
    const { user } = renderWithProviders(<Schedules />);
    await user.click(await screen.findByRole("button", { name: "New scheduled transaction" }));
    await screen.findByLabelText("Fixed amount");
    const option = matching().getByLabelText("Amount");
    expect(option).toHaveValue("exact");
    await user.selectOptions(
      within(screen.getByRole("region", { name: "What it is" })).getByRole("combobox", { name: "Amount" }),
      "Estimate",
    );
    expect(option).toHaveValue("any");
  });
});

describe("Card payments sized from the statement cycle (#674)", () => {
  it("badges a closed statement; an estimate says where it comes from on its amount", async () => {
    mockApi({
      "GET /schedules/{schedule_id}": ok(
        schedule([
          instance({ basis: "statement_close" }),
          instance({
            transaction_id: "tx-2",
            date: "2026-12-05",
            basis: "cycle_projection",
            amount: "-95.0000",
            certainty: {
              status: "estimated",
              date_estimated: false,
              amount_estimated: true,
              amount_source: "25.00 charged so far, plus 80.00 a day until Nov 20",
              amount: { state: "estimated", value: "-95", source: "history", as_of: "2026-11-01" },
              date: { state: "confirmed", value: "2026-12-05", source: "rule", as_of: "2026-11-01" },
            },
          }),
        ]),
      ),
    });
    renderWithProviders(<InstancesPanel scheduleId="s-1" scheduleName="Transfer to Card" cardPayment />);
    expect(await screen.findByText("closed statement")).toBeInTheDocument();
    expect(screen.queryByText(/projected/)).not.toBeInTheDocument();
    const cell = screen.getByRole("cell", { name: "estimated \u2212$95.00" });
    expect(await focusTip(cell.querySelector<HTMLElement>('[tabindex="0"]')!)).toHaveTextContent(
      "25.00 charged so far, plus 80.00 a day until Nov 20",
    );
    await closeTip();
  });
});

describe("Estimated amounts (#556)", () => {
  const power = listed({
    id: "s-3",
    name: "Example Power",
    payee: "Example Power",
    memo: null,
    counterparty_account_id: null,
    category_path: "expenses.fitness",
    amount_type: "estimated",
    amount: "-80.0000",
    next_amount: "-95.0000",
    next_amount_estimated: true,
    next_amount_source: "Average of the last 3 payments",
    estimate_basis: "rolling_avg_3",
  });

  it("shows ≈ −$95.00 in the table and the phone list, heard as estimated", async () => {
    mockApi(pageRoutes([power]));
    renderWithProviders(<Schedules />);
    const checking = await screen.findByRole("region", { name: "Checking" });

    const cell = within(within(checking).getByRole("table")).getByRole("cell", { name: "estimated \u2212$95.00" });
    expect(shownText(cell)).toBe("\u2248 \u2212$95.00");
    expect(cell).toHaveClass("text-muted-foreground");
    // Where the estimate comes from is a Hint on the amount (#1114), which Tab reaches.
    const cellAmount = cell.querySelector<HTMLElement>('[tabindex="0"]')!;
    expect(await focusTip(cellAmount)).toHaveTextContent("Average of the last 3 payments");
    expect(cellAmount).toHaveAccessibleDescription("Average of the last 3 payments");
    await closeTip();

    // The phone list: the same text, colour and Hint.
    const item = within(checking).getByRole("listitem");
    const amount = item.querySelector<HTMLElement>('[tabindex="0"]')!;
    expect(await hoverTip(amount)).toHaveTextContent("Average of the last 3 payments");
    expect(shownText(amount)).toBe("\u2248 \u2212$95.00");
    expect(spokenText(amount)).toBe("estimated \u2212$95.00");
    expect(amount.parentElement).toHaveClass("text-muted-foreground");
    expect(checking.textContent).not.toContain("~");
  });

  it("shows the next payment's amount, known or not, and the schedule's own once paused (#1901)", async () => {
    mockApi(
      pageRoutes([
        // A card payment whose statement has closed: known, whatever the schedule's type.
        listed({ amount_type: "estimated", amount: null, next_amount: "-280.0000", next_amount_estimated: false }),
        // Paid from the card's own schedule: the sign follows the account it is listed under.
        listed({
          id: "s-4",
          account_id: "a-2",
          counterparty_account_id: "a-1",
          amount: "10.0000",
          next_amount: "120.0000",
          next_amount_estimated: true,
          next_amount_source: "Average of the last 6 statements",
        }),
        { ...power, id: "s-5", status: "paused", next_due: null, next_amount: null, next_amount_estimated: false },
      ]),
    );
    renderWithProviders(<Schedules />);
    const table = within(await screen.findByRole("region", { name: "Checking" })).getByRole("table");
    expect(within(table).getByRole("cell", { name: "-$280.00" })).not.toHaveClass("text-muted-foreground");
    expect(within(table).getByRole("cell", { name: "estimated \u2212$120.00" })).toBeInTheDocument();
    expect(within(table).getByRole("cell", { name: "estimated \u2212$80.00" })).toBeInTheDocument();
  });

});

describe("Scheduled transactions page — load failures (#540)", () => {
  it("shows a failed schedule load as an error, not as no schedules", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /categories": ok([]),
      "GET /schedules": fail(500, "database unavailable"),
      "GET /suggestions/counts": ok({ total: 0, match: 0, schedule: 0, transfer_pair: 0 }),
    });
    renderWithProviders(<Schedules />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load scheduled transactions: database unavailable",
    );
    expect(screen.queryByText(/scheduled transactions yet/)).not.toBeInTheDocument();
  });
});

describe("cadenceLabel (#541)", () => {
  it("says a cadence in words and never shows a raw rule", () => {
    expect(cadenceLabel("FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=15")).toBe("yearly in March on the 15");
    expect(cadenceLabel("FREQ=MONTHLY;BYMONTHDAY=6,20")).toBe("semi-monthly on the 6 & 20");
    // The month's last day (#1189: detection drafts it for a month-end bill).
    expect(cadenceLabel("FREQ=MONTHLY;BYMONTHDAY=-1")).toBe("monthly on the last day");
    expect(cadenceLabel("FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=-1")).toBe("every 3 months on the last day");
    expect(cadenceLabel("FREQ=HOURLY;INTERVAL=6")).toBe("custom schedule");
    // An end and a one-time schedule (decision 211).
    expect(cadenceLabel("FREQ=MONTHLY;BYMONTHDAY=2;UNTIL=20261231")).toBe("monthly on the 2, until Dec 31, 2026");
    expect(cadenceLabel("FREQ=MONTHLY;BYMONTHDAY=2;UNTIL=20261231T235959Z\nEXDATE:20261102T000000")).toBe(
      "monthly on the 2, until Dec 31, 2026",
    );
    expect(cadenceLabel("FREQ=DAILY;COUNT=1", "2027-01-02")).toBe("once on Jan 2, 2027");
    expect(cadenceLabel("FREQ=MONTHLY;BYMONTHDAY=9;COUNT=1", "2027-01-09")).toBe("once on Jan 9, 2027");
  });
});
