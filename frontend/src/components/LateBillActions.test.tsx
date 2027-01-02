/** Late bills and unmatched entries get their actions where they are listed
 * (#1188, decision 231), on both layouts: the Overview's Needs attention
 * card (small cards) and the Needs attention page (a list). Synthetic data
 * only; money is decimal strings. */
import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { apiMock, fail, ok, type CallInit, type Route } from "../test/api";
import {
  candidateOut,
  candidatesOut,
  expectedOut,
  lateBill,
  routeAttention,
  settledReply,
  unmatchedEntry,
} from "../test/attention";
import { renderWithProviders } from "../test/render";
import NeedsAttentionPage from "../pages/NeedsAttention";
import NeedsAttention from "./NeedsAttention";
import { amountDifferenceText, daysApartText, settledText } from "./LateBillActions";

type Schemas = components["schemas"];
type Bill = Schemas["UnmatchedOut"];

/** The two places the actions are drawn, and the region that holds a type. */
const LAYOUTS = [
  {
    layout: "the Overview card",
    lines: false,
    show: () => renderWithProviders(<NeedsAttention />),
    scope: (_title: string) => screen.getByRole("region", { name: "Needs attention" }),
  },
  {
    layout: "the Needs attention page",
    lines: true,
    show: () => renderWithProviders(<NeedsAttentionPage />, { route: "/needs-attention" }),
    scope: (title: string) => screen.getByRole("region", { name: title }),
  },
];

/** Routes for a world of `bills`: the lists, each row's GET /expected and
 * what `over` adds; a link also answers `linked`. A successful action takes its row off the list, as the
 * server would. */
function world(bills: Bill[], over: Record<string, Route> = {}, detail: Partial<Schemas["ExpectedOut"]> = {},
  linked: Partial<Schemas["ActionOut"]> = {}) {
  const listed = [...bills];
  const gone = (init: CallInit) => {
    const id = init.params?.path?.transaction_id;
    const at = listed.findIndex((b) => b.transaction_id === id);
    const [bill] = at >= 0 ? listed.splice(at, 1) : [bills[0]];
    return bill;
  };
  const acted = (extra: Partial<Schemas["ActionOut"]> = {}) => (init: CallInit) => {
    const bill = gone(init);
    return ok({ transaction_id: bill.transaction_id, status: "void", date: bill.date, ...extra });
  };
  routeAttention({
    bills,
    over: {
      "GET /matching/unmatched": () => ok([...listed]),
      "GET /expected/{transaction_id}": (init) => {
        const bill = bills.find((b) => b.transaction_id === init.params?.path?.transaction_id) ?? bills[0];
        return ok(expectedOut(bill, detail));
      },
      "POST /expected/{transaction_id}/link": acted(linked),
      "POST /expected/{transaction_id}/settle": acted({ status: "posted" }),
      "POST /expected/{transaction_id}/reschedule": acted({ status: "expected" }),
      "POST /expected/{transaction_id}/skip": acted(),
      "POST /expected/{transaction_id}/remind": acted({ status: "expected", remind_on: "2026-11-18" }),
      ...over,
    },
  });
}

const calls = (method: "GET" | "POST", path: string) =>
  apiMock[method].mock.calls.filter(([p]) => p === path).map(([, init]) => init as CallInit);

const button = (name: string | RegExp) => screen.getByRole("button", { name });
const panel = (name: string) => screen.getByRole("region", { name });

async function openMore(user: ReturnType<typeof renderWithProviders>["user"], name: string) {
  await user.click(await screen.findByRole("button", { name: `More actions: ${name}` }));
  return (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
}

describe.each(LAYOUTS)("late bill actions on $layout (#1188)", ({ show, scope, lines }) => {
  it.each([
    ["payment", true, "Find payment"],
    ["income", true, "Find deposit"],
    ["transfer", true, "Find transfer"],
    ["payment", false, "Mark paid"],
    ["income", false, "Mark received"],
    ["transfer", false, "Record transfer"],
  ] as const)("names the first button for a %s (bank feed: %s): %s", async (flow, connected, label) => {
    world([lateBill(1, { flow, connected })]);
    show();
    const first = await screen.findByRole("button", { name: `${label}: Example Bill 1` });
    expect(first).toHaveTextContent(label);
    // Two visible buttons and More, in that order.
    const row = lines ? first.closest<HTMLElement>("[data-attention-line]")! : within(scope("Late bills")).getByRole("listitem");
    expect(within(row).getAllByRole("button").filter((b) => b.textContent?.trim() !== "Example Bill 1").map((b) => b.textContent)).toEqual([
      label,
      "Change expected date",
      "More",
    ]);
  });

  it.each([[true, "pending"], [false, "upcoming"]] as const)(
    "links a bill (pending: %s) to its register entry", async (pending, view) => {
    world([lateBill(1, { schedule_id: "s-1", pending })]);
    const { user } = show();
    if (lines) await user.click(await screen.findByRole("button", { name: "Example Bill 1" }));
    expect(await screen.findByRole("link", { name: lines ? "Open in register" : "Example Bill 1" })).toHaveAttribute(
      "href",
      `/accounts/a1?status=${view}&start=2026-11-10&end=2026-11-10&transaction=t1`,
    );
    expect(screen.queryByText("Review expectation")).not.toBeInTheDocument();
  });

  it("offers Skip, Edit schedule and Remind on a repeating bill; Cancel and Remind on a one-time one", async () => {
    world([lateBill(1, { schedule_id: "s-1" }), lateBill(2), lateBill(3, { schedule_id: "s-3", one_time: true })]);
    const { user } = show();
    expect(await openMore(user, "Example Bill 1")).toEqual(["Skip this payment", "Edit schedule", "Remind me tomorrow"]);
    expect(screen.getByRole("menuitem", { name: "Edit schedule" })).toHaveAttribute("href", "/schedules?edit=s-1");
    await user.keyboard("{Escape}");
    expect(await openMore(user, "Example Bill 2")).toEqual(["Cancel planned payment", "Remind me tomorrow"]);
    await user.keyboard("{Escape}");
    // A one-time schedule's payment has no series to skip or edit.
    expect(await openMore(user, "Example Bill 3")).toEqual(["Cancel planned payment", "Remind me tomorrow"]);
  });

  it("finds the payment: the automatic window, more dates, a comparison, then an explicit link", async () => {
    const near = candidateOut(1, { payee: "CITY POWER", amount: "-20.00" });
    const far = candidateOut(2, {
      payee: "CTY PWR 0042",
      date: "2026-11-30",
      amount: "-31.50",
      days_apart: 20,
      amount_difference: "-11.50",
      in_automatic_window: false,
    });
    world([lateBill(1)], {
      "GET /expected/{transaction_id}/candidates": (init) =>
        init.params?.query?.days === 30
          ? ok(candidatesOut([far, near], { days: 30, wider_days: 90 }))
          : ok(candidatesOut([near])),
      "PATCH /schedules/{schedule_id}": ok({}),
    }, {}, { bank_text: { schedule_id: "sch-1", accepted: false, offer: "CTY PWR" } });
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Find payment: Example Bill 1" }));

    const region = await screen.findByRole("region", { name: "Find payment: Example Bill 1" });
    await waitFor(() => expect(region).toHaveFocus());
    expect(
      await within(region).findByText(/^Bank transactions within 3 days of Nov 10, 2026: the dates Purser checks on its own\./),
    ).toBeInTheDocument();
    // The first search names no reach: the server uses the automatic window.
    expect(calls("GET", "/expected/{transaction_id}/candidates")[0].params?.query).toEqual({});
    const rows = () => within(within(region).getByRole("list", { name: "Bank transactions" })).getAllByRole("button");
    expect(rows().map((r) => r.textContent)).toEqual(["Nov 12, 2026CITY POWER-$20.002 days later · same amount"]);

    await user.click(within(region).getByRole("button", { name: "Search more dates" }));
    expect(await within(region).findByText(/^Bank transactions within 30 days of Nov 10, 2026\./)).toBeInTheDocument();
    expect(calls("GET", "/expected/{transaction_id}/candidates")[1].params?.query).toEqual({ days: 30 });
    // Best first, as the server ranks them.
    expect(rows().map((r) => r.textContent)).toEqual([
      "Nov 30, 2026CTY PWR 0042-$31.5020 days later · differs by -$11.50",
      "Nov 12, 2026CITY POWER-$20.002 days later · same amount",
    ]);

    // Picking a row compares; it links nothing.
    await user.click(rows()[0]);
    expect(calls("POST", "/expected/{transaction_id}/link")).toEqual([]);
    const table = within(region).getByRole("table");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Expected", "Bank transaction"]);
    expect(within(table).getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual([
      "PayeeExample Bill 1CTY PWR 0042",
      "DateNov 10, 2026Nov 30, 2026 (20 days later)",
      "Amount-$20.00-$31.50 (differs by -$11.50)",
    ]);
    expect(within(region).getByText(/outside what Purser checks on its own/)).toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Back to the list" }));
    await user.click(rows()[0]);

    await user.click(within(region).getByRole("button", { name: "Link this payment" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/link")).toEqual([
        { params: { path: { transaction_id: "t1" } }, body: { posted_id: "bank-2" } },
      ]),
    );
    const notice = await screen.findByText("Example Bill 1 is linked to its bank transaction.");
    expect(notice).toHaveAttribute("role", "status");
    if (lines) expect(notice).toHaveFocus();
    // The lists are read again: the bill is gone, the notice stays.
    await waitFor(() => expect(screen.queryByRole("link", { name: "Example Bill 1" })).not.toBeInTheDocument());
    expect(screen.queryByRole("region", { name: "Find payment: Example Bill 1" })).not.toBeInTheDocument();
    expect(screen.getByText("Example Bill 1 is linked to its bank transaction.")).toBeInTheDocument();

    // The bank's words, for next time (#1622).
    expect(screen.getByLabelText("Also match this bank text next time")).toHaveValue("CTY PWR");
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(apiMock.PATCH).toHaveBeenCalledWith("/schedules/{schedule_id}", {
      params: { path: { schedule_id: "sch-1" } },
      body: { add_payee_match_text: "CTY PWR" },
    });
    expect(await screen.findByText(/Example Bill 1 now also matches the bank text/)).toHaveTextContent("CTY PWR");
  });

  it("compares amounts from the receiving account when its bank reports a transfer", async () => {
    const bill = lateBill(1, { flow: "transfer", amount: "-20.00" });
    const receipt = candidateOut(1, { account_id: "a2", account_name: "Reserve", amount: "20.00" });
    world([bill], { "GET /expected/{transaction_id}/candidates": ok(candidatesOut([receipt])) }, {
      open: false,
      can_match: true,
      status: "pending",
    });
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Find transfer: Example Bill 1" }));
    await user.click(await screen.findByRole("button", { name: /EXAMPLE BILL PMT 1/ }));
    const comparison = screen.getByRole("row", { name: /^Amount/ });
    expect(within(comparison).getAllByRole("cell").map((cell) => cell.textContent)).toEqual([
      "$20.00", "$20.00 (same amount)",
    ]);
  });

  it("goes back to a fresh list when the bank transaction was taken meanwhile (422)", async () => {
    world([lateBill(1)], {
      "GET /expected/{transaction_id}/candidates": ok(candidatesOut([candidateOut(1)])),
      "POST /expected/{transaction_id}/link": fail(422, "posted transaction already has a live match"),
    });
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Find payment: Example Bill 1" }));
    const region = await screen.findByRole("region", { name: "Find payment: Example Bill 1" });
    await user.click(await within(region).findByRole("button", { name: /EXAMPLE BILL PMT 1/ }));
    await user.click(within(region).getByRole("button", { name: "Link this payment" }));
    expect(await within(region).findByRole("alert")).toHaveTextContent("posted transaction already has a live match");
    // Back on the list, read again; the bill is still open.
    expect(within(region).getByRole("list", { name: "Bank transactions" })).toBeInTheDocument();
    await waitFor(() => expect(calls("GET", "/expected/{transaction_id}/candidates")).toHaveLength(2));
    expect(screen.getByRole(lines ? "button" : "link", { name: "Example Bill 1" })).toBeInTheDocument();
  });

  it("says when nothing fits the window, offers more dates, and Cancel hands focus back", async () => {
    world([lateBill(1)], { "GET /expected/{transaction_id}/candidates": ok(candidatesOut([])) });
    const { user } = show();
    const opener = await screen.findByRole("button", { name: "Find payment: Example Bill 1" });
    await user.click(opener);
    expect(opener).toHaveAttribute("aria-expanded", "true");
    const region = await screen.findByRole("region", { name: "Find payment: Example Bill 1" });
    expect(
      await within(region).findByText(
        "No bank transaction within 3 days of Nov 10, 2026 could be this one. Search more dates to look further.",
      ),
    ).toBeInTheDocument();
    expect(within(region).getByRole("button", { name: "Search more dates" })).toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("region", { name: "Find payment: Example Bill 1" })).not.toBeInTheDocument();
    expect(opener).toHaveFocus();
    expect(opener).toHaveAttribute("aria-expanded", "false");
  });

  it("marks a bill paid with the amount and date confirmed, the row's sign re-applied", async () => {
    world([lateBill(1, { connected: false, amount: "-20.0000" })]);
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Mark paid: Example Bill 1" }));
    const region = await screen.findByRole("region", { name: "Mark paid: Example Bill 1" });
    expect(
      await within(region).findByText(/^Records this payment from Example Card as paid, with the amount and date it actually had\. No bank feeds this account/),
    ).toBeInTheDocument();
    const amount = within(region).getByLabelText("Amount paid");
    expect(amount).toHaveValue("20.00");
    expect(within(region).getByLabelText("Date")).toHaveValue("2026-11-10");

    // Not a number: nothing is sent.
    await user.clear(amount);
    await user.type(amount, "about 20");
    await user.click(within(region).getByRole("button", { name: "Mark paid" }));
    expect(within(region).getByRole("alert")).toHaveTextContent("Enter the amount as a number, such as 84.25.");
    expect(calls("POST", "/expected/{transaction_id}/settle")).toEqual([]);

    await user.clear(amount);
    await user.type(amount, "22.5");
    await user.clear(within(region).getByLabelText("Date"));
    await user.type(within(region).getByLabelText("Date"), "2026-11-14");
    await user.click(within(region).getByRole("button", { name: "Mark paid" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/settle")).toEqual([
        { params: { path: { transaction_id: "t1" } }, body: { amount: "-22.5", date: "2026-11-14" } },
      ]),
    );
    expect(await screen.findByText("Example Bill 1 is recorded: -$22.50 on Nov 14, 2026.")).toBeInTheDocument();
  });

  it("marks income received without a sign, and names both accounts of a transfer", async () => {
    const income = lateBill(1, { connected: false, flow: "income", amount: "40.00" });
    const transfer = lateBill(2, { connected: false, flow: "transfer", amount: "-25.00", account_name: "Wallet" });
    routeAttention({
      bills: [income, transfer],
      over: {
        "GET /expected/{transaction_id}": (init) =>
          init.params?.path?.transaction_id === "t1"
            ? ok(expectedOut(income))
            : ok(expectedOut(transfer, { counterparty_name: "Envelope" })),
        "POST /expected/{transaction_id}/settle": ok({ transaction_id: "t1", status: "posted", date: "2026-11-10" }),
      },
    });
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Record transfer: Example Bill 2" }));
    const moved = await screen.findByRole("region", { name: "Record transfer: Example Bill 2" });
    expect(
      await within(moved).findByText(/^Records this transfer on both accounts, Wallet and Envelope, with the amount/),
    ).toBeInTheDocument();
    expect(within(moved).getByLabelText("Amount moved")).toHaveValue("25.00");

    // Opening another row's panel replaces this one.
    await user.click(screen.getByRole("button", { name: "Mark received: Example Bill 1" }));
    const received = await screen.findByRole("region", { name: "Mark received: Example Bill 1" });
    expect(screen.queryByRole("region", { name: "Record transfer: Example Bill 2" })).not.toBeInTheDocument();
    await user.click(await within(received).findByRole("button", { name: "Mark received" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/settle")[0].body).toEqual({ amount: "40.00", date: "2026-11-10" }),
    );
  });

  it("changes the expected date from choices counted from the ledger day, for this payment only", async () => {
    world([lateBill(1, { schedule_id: "s-1" })]);
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Change expected date: Example Bill 1" }));
    const region = await screen.findByRole("region", { name: "Change expected date: Example Bill 1" });
    await within(region).findByRole("group", { name: "New expected date" });
    // The ledger day is 2026-11-17 (the server's, never the browser's).
    expect(within(region).getAllByRole("radio").map((r) => r.closest("label")?.textContent)).toEqual([
      "Today (Nov 17, 2026)",
      "Tomorrow (Nov 18, 2026)",
      "In one week (Nov 24, 2026)",
      "Choose date",
    ]);
    expect(
      within(region).getByText("Expected Nov 10, 2026. Changes this payment only. The rest of the series keeps its dates."),
    ).toBeInTheDocument();
    await user.click(within(region).getByRole("radio", { name: "Tomorrow (Nov 18, 2026)" }));
    await user.click(within(region).getByRole("button", { name: "Change date" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/reschedule")).toEqual([
        { params: { path: { transaction_id: "t1" } }, body: { date: "2026-11-18" } },
      ]),
    );
    expect(await screen.findByText("Example Bill 1 is now expected Nov 18, 2026.")).toBeInTheDocument();
  });

  it("takes a chosen date no earlier than the ledger day, and says a one-time payment has no series", async () => {
    world([lateBill(1)]);
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Change expected date: Example Bill 1" }));
    const region = await screen.findByRole("region", { name: "Change expected date: Example Bill 1" });
    expect(await within(region).findByText("Expected Nov 10, 2026. Changes this payment only.")).toBeInTheDocument();
    await user.click(within(region).getByRole("radio", { name: "Choose date" }));
    const input = within(region).getByLabelText("Date");
    expect(input).toHaveAttribute("min", "2026-11-17");
    // Nothing chosen yet: nothing is sent.
    await user.click(within(region).getByRole("button", { name: "Change date" }));
    expect(within(region).getByRole("alert")).toHaveTextContent("Choose a date.");
    await user.type(input, "2026-12-01");
    await user.click(within(region).getByRole("button", { name: "Change date" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/reschedule")[0]?.body).toEqual({ date: "2026-12-01" }),
    );
  });

  it("confirms a skip with the payee, date and the series' next date; Keep it changes nothing", async () => {
    world([lateBill(1, { schedule_id: "s-1" })], {}, { next_date: "2026-12-10" });
    const { user } = show();
    await openMore(user, "Example Bill 1");
    await user.click(screen.getByRole("menuitem", { name: "Skip this payment" }));
    const region = await screen.findByRole("region", { name: "Skip this payment: Example Bill 1" });
    await waitFor(() => expect(region).toHaveFocus());
    expect(
      await within(region).findByText(
        "Skip Example Bill 1, -$20.00 expected Nov 10, 2026? The next one is expected Dec 10, 2026.",
      ),
    ).toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Keep it" }));
    expect(screen.queryByRole("region", { name: "Skip this payment: Example Bill 1" })).not.toBeInTheDocument();
    expect(calls("POST", "/expected/{transaction_id}/skip")).toEqual([]);
    expect(screen.getByRole("button", { name: "More actions: Example Bill 1" })).toHaveFocus();

    await openMore(user, "Example Bill 1");
    await user.click(screen.getByRole("menuitem", { name: "Skip this payment" }));
    const again = await screen.findByRole("region", { name: "Skip this payment: Example Bill 1" });
    await user.click(await within(again).findByRole("button", { name: "Skip this payment" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/skip")).toEqual([{ params: { path: { transaction_id: "t1" } } }]),
    );
    expect(await screen.findByText("Example Bill 1 is skipped.")).toBeInTheDocument();
  });

  it("confirms cancelling a one-time payment: it will not be expected again", async () => {
    world([lateBill(1)]);
    const { user } = show();
    await openMore(user, "Example Bill 1");
    await user.click(screen.getByRole("menuitem", { name: "Cancel planned payment" }));
    const region = await screen.findByRole("region", { name: "Cancel planned payment: Example Bill 1" });
    expect(
      await within(region).findByText(
        "Cancel Example Bill 1, -$20.00 expected Nov 10, 2026? It will not be expected again.",
      ),
    ).toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Cancel planned payment" }));
    await waitFor(() => expect(calls("POST", "/expected/{transaction_id}/skip")).toHaveLength(1));
    expect(await screen.findByText("Example Bill 1 is cancelled.")).toBeInTheDocument();
  });

  it("reminds tomorrow with one call and says when the bill comes back", async () => {
    world([lateBill(1, { schedule_id: "s-1" })]);
    const { user } = show();
    await openMore(user, "Example Bill 1");
    await user.click(screen.getByRole("menuitem", { name: "Remind me tomorrow" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/remind")).toEqual([{ params: { path: { transaction_id: "t1" } } }]),
    );
    const said = await screen.findByText("You will see Example Bill 1 again tomorrow (Nov 18, 2026).");
    expect(said).toHaveAttribute("role", "status");
    // No panel opened for it, and the bill left the list.
    expect(screen.queryByRole("region", { name: /: Example Bill 1$/ })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("link", { name: "Example Bill 1" })).not.toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(/You will see Example Bill 1/)).not.toBeInTheDocument();
  });

  /** A bill the matcher settled after the page loaded: every write answers
   * 409, then GET /expected says what settled it. */
  const MATCHED = "Example Bill 1 was already matched to CTY PWR 0042 (-$91.50, Nov 12, 2026) automatically. Nothing was changed.";
  function settledWorld(bill: Bill, path: string) {
    let asked = false;
    const listed = [bill];
    routeAttention({
      bills: [bill],
      over: {
        "GET /matching/unmatched": () => ok([...listed]),
        "GET /expected/{transaction_id}": () =>
          asked
            ? ok(
                expectedOut(bill, {
                  open: false,
                  status: "void",
                  resolution: {
                    kind: "matched",
                    auto: true,
                    transaction_id: "bank-9",
                    date: "2026-11-12",
                    amount: "-91.50",
                    payee: "CTY PWR 0042",
                  },
                }),
              )
            : ok(expectedOut(bill, { next_date: "2026-12-10" })),
        "GET /expected/{transaction_id}/candidates": ok(candidatesOut([candidateOut(1)])),
        [path]: () => {
          asked = true;
          listed.length = 0;
          return settledReply({ kind: "matched", auto: true, transaction_id: "bank-9", date: "2026-11-12" });
        },
      },
    });
  }

  it.each([
    ["link", lateBill(1), async (user: ReturnType<typeof renderWithProviders>["user"]) => {
      await user.click(await screen.findByRole("button", { name: "Find payment: Example Bill 1" }));
      await user.click(await screen.findByRole("button", { name: /EXAMPLE BILL PMT 1/ }));
      await user.click(button("Link this payment"));
    }],
    ["settle", lateBill(1, { connected: false }), async (user: ReturnType<typeof renderWithProviders>["user"]) => {
      await user.click(await screen.findByRole("button", { name: "Mark paid: Example Bill 1" }));
      await user.click(await within(panel("Mark paid: Example Bill 1")).findByRole("button", { name: "Mark paid" }));
    }],
    ["reschedule", lateBill(1), async (user: ReturnType<typeof renderWithProviders>["user"]) => {
      await user.click(await screen.findByRole("button", { name: "Change expected date: Example Bill 1" }));
      await user.click(await screen.findByRole("button", { name: "Change date" }));
    }],
    ["skip", lateBill(1, { schedule_id: "s-1" }), async (user: ReturnType<typeof renderWithProviders>["user"]) => {
      await openMore(user, "Example Bill 1");
      await user.click(screen.getByRole("menuitem", { name: "Skip this payment" }));
      await user.click(
        await within(await screen.findByRole("region", { name: "Skip this payment: Example Bill 1" })).findByRole("button", {
          name: "Skip this payment",
        }),
      );
    }],
    ["remind", lateBill(1), async (user: ReturnType<typeof renderWithProviders>["user"]) => {
      await openMore(user, "Example Bill 1");
      await user.click(screen.getByRole("menuitem", { name: "Remind me tomorrow" }));
    }],
  ] as const)("a %s on a bill settled meanwhile changes nothing and says what settled it (409)", async (action, bill, act) => {
    settledWorld(bill, `POST /expected/{transaction_id}/${action}`);
    const { user } = show();
    await act(user);
    const notice = await screen.findByText(MATCHED);
    expect(notice).toHaveAttribute("role", "status");
    // The panel is closed and the lists were read again: the bill is gone,
    // the notice stays until it is dismissed.
    expect(screen.queryByRole("region", { name: /: Example Bill 1$/ })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("link", { name: "Example Bill 1" })).not.toBeInTheDocument());
    expect(calls("GET", "/matching/unmatched").length).toBeGreaterThan(1);
    expect(screen.getByText(MATCHED)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(MATCHED)).not.toBeInTheDocument();
  });

  it("opening a panel on a bill that is no longer open says so at once, with no write", async () => {
    const bill = lateBill(1, { connected: false });
    routeAttention({
      bills: [bill],
      over: {
        "GET /expected/{transaction_id}": ok(
          expectedOut(bill, {
            open: false,
            status: "posted",
            resolution: { kind: "posted", status: "posted", transaction_id: "t1", date: "2026-11-11", amount: "-20.00" },
          }),
        ),
      },
    });
    const { user } = show();
    await user.click(await screen.findByRole("button", { name: "Mark paid: Example Bill 1" }));
    expect(
      await screen.findByText("Example Bill 1 was already recorded as paid: -$20.00 on Nov 11, 2026. Nothing was changed."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Mark paid: Example Bill 1" })).not.toBeInTheDocument();
    expect(apiMock.POST).not.toHaveBeenCalled();
    expect(calls("GET", "/matching/unmatched").length).toBeGreaterThan(1);
  });
});

describe.each(LAYOUTS)("unmatched entries on $layout (#1188)", ({ show, scope, lines }) => {
  it("lists them as their own type, each with Find transaction and Edit entry", async () => {
    world([unmatchedEntry(1), unmatchedEntry(2)], {
      "GET /expected/{transaction_id}/candidates": ok(candidatesOut([candidateOut(1)])),
    });
    const { user } = show();
    const region = await waitFor(() => scope("Unmatched entries"));
    await within(region).findByRole("button", { name: "Find transaction: Example Entry 1" });
    const rows = lines ? [...region.querySelectorAll<HTMLElement>("[data-attention-line]")] : within(region).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    // An entry happened on its date: "dated", not "expected".
    expect(rows[0]).toHaveTextContent(lines ? "dated 9 days ago" : "dated Nov 10, 2026");
    if (lines) await user.click(within(rows[0]).getByRole("button", { name: "Example Entry 1" }));
    expect(within(rows[0]).getByRole("link", { name: lines ? "Open in register" : "Example Entry 1" })).toHaveAttribute(
      "href",
      "/accounts/a1?status=unmatched&start=2026-11-10&end=2026-11-10&transaction=e1",
    );
    // Two actions and no More menu.
    expect(within(rows[0]).getAllByRole("button").filter((b) => b.textContent?.trim() !== "Example Entry 1").map((b) => b.textContent)).toEqual(["Find transaction"]);
    expect(within(rows[0]).getByRole("link", { name: "Edit entry: Example Entry 1" })).toHaveAttribute(
      "href",
      "/accounts/a1?status=unmatched&start=2026-11-10&end=2026-11-10&transaction=e1&edit=1",
    );
    expect(within(region).queryByRole("button", { name: /^More actions/ })).not.toBeInTheDocument();
    expect(within(rows[1]).getAllByRole("button").filter((b) => b.textContent?.trim() !== "Example Entry 2").map((b) => b.textContent)).toEqual(["Find transaction"]);

    await user.click(within(rows[0]).getByRole("button", { name: "Find transaction: Example Entry 1" }));
    const find = await screen.findByRole("region", { name: "Find transaction: Example Entry 1" });
    expect(await within(find).findByText(/Pick one to compare it with your entry\./)).toBeInTheDocument();
    await user.click(await within(find).findByRole("button", { name: /EXAMPLE BILL PMT 1/ }));
    await user.click(within(find).getByRole("button", { name: "Link this transaction" }));
    await waitFor(() =>
      expect(calls("POST", "/expected/{transaction_id}/link")).toEqual([
        { params: { path: { transaction_id: "e1" } }, body: { posted_id: "bank-1" } },
      ]),
    );
    const notice = await screen.findByText("Example Entry 1 is linked to its bank transaction.");
    expect(notice).toBeInTheDocument();
    if (lines) {
      await waitFor(() => expect(calls("GET", "/matching/unmatched").length).toBeGreaterThan(1));
      expect([...region.querySelectorAll("[data-attention-line]")].map((line) => line.id)).toEqual([
        "attention-card-e1", "attention-card-e2",
      ]);
      expect(notice).toHaveFocus();
      expect(within(rows[0]).queryByRole("button", { name: "Example Entry 1" })).not.toBeInTheDocument();
      expect(rows[0].querySelector("[aria-expanded]")).not.toBeInTheDocument();
    }
  });

  it("keeps late bills and unmatched entries apart, each with its own count", async () => {
    world([lateBill(1), unmatchedEntry(1)]);
    show();
    await screen.findByRole(lines ? "button" : "link", { name: "Example Bill 1" });
    expect(screen.getAllByText(/Unmatched entries/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Late bills/).length).toBeGreaterThan(0);
    // One read feeds both types.
    expect(calls("GET", "/matching/unmatched")).toHaveLength(1);
  });
});

describe("a waiting bank-text question in an attention row", () => {
  it("keeps the next bill’s action panel open when the previous link responds", async () => {
    let finish!: (reply: ReturnType<typeof ok>) => void;
    const response = new Promise<ReturnType<typeof ok>>((resolve) => { finish = resolve; });
    world([lateBill(1), lateBill(2)], {
      "GET /expected/{transaction_id}/candidates": ok(candidatesOut([candidateOut(1)])),
      "POST /expected/{transaction_id}/link": () => response,
    });
    const { user } = renderWithProviders(<NeedsAttentionPage />, { route: "/needs-attention" });
    await user.click(await screen.findByRole("button", { name: "Find payment: Example Bill 1" }));
    const first = within(await screen.findByRole("region", { name: "Find payment: Example Bill 1" }));
    await user.click(await first.findByRole("button", { name: /EXAMPLE BILL PMT 1/ }));
    await user.click(first.getByRole("button", { name: "Link this payment" }));
    await user.click(screen.getByRole("button", { name: "Change expected date: Example Bill 2" }));
    expect(await screen.findByRole("button", { name: "Change date" })).toBeVisible();
    finish(ok({ transaction_id: "t1", status: "posted", date: "2026-11-10",
      bank_text: { schedule_id: "sch-1", accepted: false, offer: "EXAMPLE BILL" } }));
    expect(await screen.findByText("Question waiting")).toBeVisible();
    expect(screen.getByRole("button", { name: "Change date" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Example Bill 2" })).toHaveAttribute("aria-expanded", "true");
  });

  it.each([
    { bill: lateBill(1), type: "Late bills", name: "Example Bill 1", find: "Find payment", link: "Link this payment" },
    { bill: unmatchedEntry(1), type: "Unmatched entries", name: "Example Entry 1", find: "Find transaction", link: "Link this transaction" },
  ])("shows a waiting question for $type and closes the panel when declined", async ({ bill, type, name, find, link }) => {
    world([bill], {
      "GET /expected/{transaction_id}/candidates": ok(candidatesOut([candidateOut(1)])),
    }, {}, { bank_text: { schedule_id: "sch-1", accepted: false, offer: "EXAMPLE BILL" } });
    const { user } = renderWithProviders(<NeedsAttentionPage />, { route: "/needs-attention" });
    const section = within(await screen.findByRole("region", { name: type }));
    const line = await section.findByRole("button", { name });
    const row = within(line.closest<HTMLElement>("[data-attention-line]")!);
    await user.click(row.getByRole("button", { name: `${find}: ${name}` }));
    await user.click(await row.findByRole("button", { name: /EXAMPLE BILL PMT 1/ }));
    await user.click(row.getByRole("button", { name: link }));
    await row.findByText(`${name} is linked to its bank transaction.`);
    expect(line).toHaveAttribute("aria-expanded", "true");
    await user.click(line);
    expect(row.getByText("Question waiting")).toBeVisible();
    await user.click(line);
    expect(row.getByLabelText("Also match this bank text next time")).toHaveValue("EXAMPLE BILL");
    await user.click(row.getByRole("button", { name: "No thanks" }));
    expect(row.queryByText("Question waiting")).not.toBeInTheDocument();
    expect(row.queryByRole("region", { name })).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name })).not.toBeInTheDocument();
  });
});

describe("unmatched entries on the Overview card: See all (#1188)", () => {
  it("shows the first three, then See all N unmatched entries", async () => {
    world([1, 2, 3, 4].map((n) => unmatchedEntry(n)));
    renderWithProviders(<NeedsAttention />);
    expect(await screen.findByRole("link", { name: "Example Entry 3" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Example Entry 4" })).not.toBeInTheDocument();
    const all = screen.getByRole("link", {
      name: "See all 4 unmatched entries: Unmatched entries, on the Needs attention page",
    });
    expect(all).toHaveAttribute("href", "/needs-attention?type=unmatched_entries");
  });
});

describe("the words for what settled a row (#1188)", () => {
  it.each([
    [{ kind: "matched", auto: false, payee: "CITY POWER", amount: "-80.00", date: "2026-12-06" }, "City Power was already matched to CITY POWER (-$80.00, Dec 6, 2026). Nothing was changed."],
    [{ kind: "matched", auto: true, description: "ACH DEBIT", amount: "-80.00", date: "2026-12-06" }, "City Power was already matched to ACH DEBIT (-$80.00, Dec 6, 2026) automatically. Nothing was changed."],
    // A 409's own resolution carries no payee or amount.
    [{ kind: "matched", auto: true, date: "2026-12-06" }, "City Power was already matched to a bank transaction (Dec 6, 2026) automatically. Nothing was changed."],
    [{ kind: "posted", amount: "-84.25", date: "2026-12-05" }, "City Power was already recorded as paid: -$84.25 on Dec 5, 2026. Nothing was changed."],
    [{ kind: "skipped" }, "City Power was already skipped. Nothing was changed."],
    [{ kind: "cancelled" }, "City Power was already cancelled. Nothing was changed."],
    [{ kind: "removed" }, "City Power: its schedule changed and no longer plans it. Nothing was changed."],
    [{ kind: "changed" }, "City Power changed since this page loaded. Nothing was changed."],
  ] as [Schemas["ResolutionOut"], string][])("%j", (resolution, text) => {
    expect(settledText("City Power", resolution)).toBe(text);
  });

  it("says how far a bank transaction is from the expected one", () => {
    expect([0, 1, 2, -1, -3].map(daysApartText)).toEqual(["same day", "1 day later", "2 days later", "1 day earlier", "3 days earlier"]);
    expect(["0.00", "0", "-11.50", "4.0000"].map(amountDifferenceText)).toEqual([
      "same amount",
      "same amount",
      "differs by -$11.50",
      "differs by +$4.00",
    ]);
  });
});
