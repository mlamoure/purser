import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Link, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { payoff, scenario, terms } from "../components/loans/loanTestFixtures";
import { apiMock, fail, mockApi, ok, type Reply } from "../test/api";
import { accountOut, balanceChartRoute } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import AccountRegister from "./AccountRegister";

const loan = accountOut({ id: "loan-1", name: "Example mortgage", type: "loan", path: "liabilities.mortgage", balance: "-420744.72" });

function routes(loanTerms: typeof terms | null = terms, projection = payoff, otherType = "checking") {
  mockApi({
    "GET /clock": ok({ ledger_today: payoff.as_of, timezone: "UTC" }),
    "GET /accounts/{account_id}": (init) => ok(init.params?.path?.account_id === loan.id ? loan : accountOut({ type: otherType })),
    "GET /accounts/{account_id}/loan-terms": ok(loanTerms),
    "GET /accounts/{account_id}/payoff": ok(projection),
    "GET /accounts/{account_id}/equity": ok({ has_linked_loans: false, loans: [] }),
    "GET /accounts/{account_id}/charts/balance": balanceChartRoute,
    "GET /transactions": ok({ items: [], total: 0, limit: 50, offset: 0 }),
    "GET /matching/transfer-candidates": ok([]),
    "GET /matching/proposed": ok([]),
    "GET /categories": ok([]),
    "GET /accounts": ok([]),
  });
}

function renderAccount(id = loan.id) {
  return renderWithProviders(
    <>
      <Link to="/accounts/a-1">Open checking</Link>
      <Link to="/accounts/loan-1">Open mortgage</Link>
      <Routes>
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
      </Routes>
    </>,
    { route: `/accounts/${id}` },
  );
}

describe("Loan account register (#1290)", () => {
  it("uses the dated balance for the payoff while keeping the ordinary header balance and existing actions", async () => {
    routes();
    const { user } = renderAccount();
    const card = within(await screen.findByRole("region", { name: "Loan" }));
    expect(screen.getByText("-$420,744.72")).toBeInTheDocument();
    expect(await card.findByText("6.375%")).toBeInTheDocument();
    expect(card.getByText(/Next due/)).toHaveTextContent("Next due Jan 1, 2027: $2,807.41 required");
    expect(card.getByText(/scheduled monthly/)).toHaveTextContent("$3,107.41 scheduled monthly");
    expect(card.getByRole("link", { name: "Example home" })).toHaveAttribute("href", "/accounts/property-1");
    expect(card.getByText("$102,470.76")).toBeInTheDocument();
    expect(card.getByText("Interest paid in 2026 so far")).toBeInTheDocument();
    expect(card.getByText("$27,236.71")).toBeInTheDocument();
    expect(card.getByText("$326,969.99")).toBeInTheDocument();
    expect(card.getByText(/about \$131,000 less/)).toBeInTheDocument();
    expect(card.getByText(/original date May 2053/)).toBeInTheDocument();
    expect(card.getByRole("button", { name: "Record balance" })).toBeInTheDocument();
    expect(card.getByRole("button", { name: "Change balance" })).toBeInTheDocument();
    await user.click(card.getByRole("button", { name: "Edit terms" }));
    expect(await screen.findByRole("heading", { name: "Loan terms" })).toBeInTheDocument();
    expect(screen.getByLabelText("Kind")).toHaveFocus();
    expect(await screen.findByText(/From the balance on Dec 12, 2026 \(\$421,744\.72\)/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Range" })).not.toBeInTheDocument();
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/accounts/{account_id}/charts/balance")).toBe(false);
  });

  it("opens the selected historical month in the register", async () => {
    routes();
    renderAccount();
    const chart = await screen.findByRole("img", { name: /loan payoff and balance history/i });
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(screen.getByLabelText("Start date")).toHaveValue("2026-10-01");
    expect(screen.getByLabelText("End date")).toHaveValue("2026-10-31");
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/transactions", {
      params: { query: expect.objectContaining({ account: loan.id, start: "2026-10-01", end: "2026-10-31" }) },
    }));
  });

  it("shows Recorded through Today and all scenario figures together on future dates", async () => {
    routes();
    mockApi({
      "GET /accounts/{account_id}/payoff": ({ params }) => ok(params?.query?.extra ? scenario : payoff),
    });
    renderAccount();
    const region = within(await screen.findByRole("region", { name: "Payoff" }));
    const chart = region.getByRole("img");
    const card = region.getByTestId("chart-day-card");
    const values = () => [...card.querySelectorAll("tbody tr")].map((row) =>
      [...row.querySelectorAll("th, td")].map((cell) => cell.textContent));
    fireEvent.keyDown(chart, { key: "Home" });
    // A past date compares what was recorded with what the original schedule
    // would have been (decision 350).
    expect(values()).toEqual([
      ["Recorded", "$425,000.00", "$97,968.54"],
      ["Original schedule", "$431,000.00", "$84,500.00"],
    ]);
    expect(region.getByTestId("chart-header")).toHaveTextContent(
      "Recorded, balance $425,000.00, interest $97,968.54. Original schedule, balance $431,000.00, interest $84,500.00.",
    );
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(values()).toEqual([
      ["Recorded", "$421,744.72", "$102,470.76"],
      ["Original schedule", "$430,000.00", "$86,800.00"],
    ]);
    // Touch at the plot's right edge reads the final date.
    fireEvent.pointerDown(chart, { pointerType: "touch", clientX: 708 });
    fireEvent.pointerUp(chart, { pointerType: "touch", clientX: 708 });
    fireEvent.pointerLeave(chart, { pointerType: "touch", clientX: 708 });
    fireEvent.click(chart);
    expect(values()).toEqual([
      ["Your schedule", "$0.00", "$429,440.75"],
      ["Required payments", "$0.00", "$528,416.95"],
      ["Original schedule", "$0.00", "$560,672.48"],
    ]);
    fireEvent.change(region.getByLabelText("Extra each payment"), { target: { value: "125.00" } });
    await region.findByTestId("chart-line-what_if-interest");
    expect(values()).toEqual([
      ["Your schedule", "$0.00", "$429,440.75"],
      ["Required payments", "$0.00", "$528,416.95"],
      ["What-if", "$0.00", "$405,093.21"],
      ["Original schedule", "$0.00", "$560,672.48"],
    ]);
    expect(region.getByTestId("chart-header")).toHaveTextContent("What-if, balance $0.00, interest $405,093.21.");
    fireEvent.pointerLeave(chart, { pointerType: "mouse" });
    expect(card).toHaveClass("hidden");
  });

  it("draws the Original schedule's interest and labels value steps on the y axis", async () => {
    routes();
    renderAccount();
    const region = within(await screen.findByRole("region", { name: "Payoff" }));
    const balance = region.getByTestId("chart-line-original");
    const interest = region.getByTestId("chart-line-original-interest");
    expect(interest).toHaveAttribute("stroke-dasharray", balance.getAttribute("stroke-dasharray")!);
    expect(interest.getAttribute("stroke")).toContain("--payoff-original-lightness");
    expect(interest.getAttribute("stroke")).toContain("--color-loan-scenario");
    expect(region.queryByTestId("chart-end-original-interest")).not.toBeInTheDocument();
    const interestLegend = within(region.getByRole("list", { name: "Interest lines" }));
    expect(interestLegend.getByText("Original schedule")).toBeInTheDocument();
    // The high ($560,672.48) and low ($0) keep their labels; the round steps
    // between them are labelled the same way.
    const steps = region.getAllByTestId("chart-value-step").map((step) => step.textContent);
    expect(steps).toEqual(["$200k", "$400k"]);
    const chart = region.getByRole("img");
    expect(chart).toHaveTextContent("$560.7k");
    expect(chart).toHaveTextContent("$0");
  });

  it("keeps the old page for loans without terms and opens the add panel from either entry point", async () => {
    routes(null);
    const { user } = renderAccount();
    const card = within(await screen.findByRole("region", { name: "Loan balance" }));
    await user.click(await card.findByRole("button", { name: "Add loan terms" }));
    expect(await screen.findByRole("heading", { name: "Loan terms" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(screen.getByRole("button", { name: "Account options" }));
    await user.click(await screen.findByRole("menuitem", { name: "Loan terms…" }));
    expect(await screen.findByRole("heading", { name: "Loan terms" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Payoff" })).not.toBeInTheDocument();
    expect(apiMock.GET.mock.calls.some(([path]) => path === "/accounts/{account_id}/charts/balance")).toBe(true);
  });

  it.each(["checking", "property", "credit_card"])("keeps the loan UI off a %s account", async (type) => {
    routes(terms, payoff, type);
    const { user } = renderAccount("a-1");
    await user.click(await screen.findByRole("button", { name: "Account options" }));
    expect(await screen.findByRole("menuitem", { name: "Rename…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Loan terms…" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Payoff" })).not.toBeInTheDocument();
    expect(apiMock.GET.mock.calls.some(([path]) => path.endsWith("/loan-terms"))).toBe(false);
  });

  it("shows adjustable, balloon, interest-only and no-draw figures from the payoff response, with no schedule row when there is no schedule", async () => {
    routes({ ...terms, kind: "heloc" }, {
      ...payoff,
      kind: "heloc",
      rate_type: "adjustable",
      has_payment_schedule: false,
      scheduled_payment: null,
      scheduled_cadence: null,
      next_due_amount: null,
      next_rate_change_on: "2027-07-01",
      interest_only_until: "2028-01-15",
      assumes_no_draws: true,
      lifetime_interest_saved: null,
      caps_payoff_on: "2055-11-01",
      comparison: payoff.comparison.map((row) => ({ ...row, balance_grows: row.kind === "required" })),
      curves: {
        ...payoff.curves,
        required: { ...payoff.curves.required, balloon: { date: "2052-02-01", amount: "25369.64" }, balance_grows: true },
      },
    });
    renderAccount();
    expect(await screen.findByText("Next change Jul 1, 2027")).toBeInTheDocument();
    expect(screen.getByText("Interest only until Jan 15, 2028")).toBeInTheDocument();
    expect(screen.getByText("If the rate rises to its caps · Nov 2055")).toBeInTheDocument();
    expect(screen.getByText("Projected payoff assumes no new draws.")).toBeInTheDocument();
    expect(screen.getByText("Balloon of $25,369.64 due Feb 1, 2052")).toBeInTheDocument();
    expect(screen.getByText("This payment does not cover the interest; the balance grows.")).toBeInTheDocument();
    expect(screen.getByLabelText("Rate from next change (%)")).toBeInTheDocument();
    const comparison = within(screen.getByRole("region", { name: "Payoff comparison" }));
    expect(comparison.queryByRole("rowheader", { name: "Your schedule" })).not.toBeInTheDocument();
    expect(screen.getByText(/Next due/)).toHaveTextContent(/^Next due Jan 1, 2027$/);
    expect(screen.queryByText(/less over the life/)).not.toBeInTheDocument();
  });

  it("updates only the scenario path and table, clears them immediately, and drops the inputs on account navigation", async () => {
    routes();
    mockApi({
      "GET /accounts/{account_id}/payoff": ({ params }) => {
        const query = params?.query;
        if (query?.once_amount) return ok({ ...scenario, what_if: { ...scenario.what_if!, recast: query.recast === true } });
        if (query?.extra) return ok({
          ...scenario,
          curves: { ...scenario.curves, what_if: { ...scenario.curves.what_if!, points: [
            scenario.curves.what_if!.points[0],
            { date: "2033-12-01", balance_owed: "320000.00", cumulative_interest: "250000.00" },
            scenario.curves.what_if!.points.at(-1)!,
          ] } },
        });
        return ok(payoff);
      },
    });
    const { user } = renderAccount();
    const chart = await screen.findByRole("img", { name: /loan payoff and balance history/i });
    const reveal = chart.querySelector(".chart-reveal");
    const scheduleLine = screen.getByTestId("chart-line-scheduled");
    const scheduleInterest = screen.getByTestId("chart-line-scheduled-interest");
    const originalPath = scheduleLine.getAttribute("d");
    const extra = screen.getByLabelText("Extra each payment");
    const once = screen.getByLabelText("One-time payment");
    const on = screen.getByLabelText("On");
    fireEvent.change(once, { target: { value: "10000.00" } });
    fireEvent.change(on, { target: { value: "2027-03-01" } });
    await user.click(screen.getByRole("checkbox", { name: /recast after it/i }));
    const whatIf = await screen.findByTestId("chart-line-what_if");
    expect(whatIf.parentElement?.closest("[clip-path]")).toBe(scheduleLine.closest("[clip-path]"));
    expect(whatIf.getAttribute("clip-path")).toEqual(screen.getByTestId("chart-line-what_if-interest").getAttribute("clip-path"));
    const firstScenarioReveal = [...chart.querySelectorAll(".chart-reveal")][1];
    expect(firstScenarioReveal).toBeDefined();
    const comparison = within(screen.getByRole("region", { name: "Payoff comparison" }));
    expect(comparison.getByText("$3,107.41 + $10,000.00 once")).toBeInTheDocument();
    expect(comparison.getByText("6 yr sooner · $123,323.74 less")).toBeInTheDocument();
    expect(screen.getByText(/11 months sooner than your schedule and \$24,347.54 less interest/)).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/accounts/{account_id}/payoff", expect.objectContaining({
      params: { path: { account_id: loan.id }, query: { once_amount: "10000.00", once_on: "2027-03-01", recast: true } },
    }));

    const firstPath = whatIf.getAttribute("d");
    fireEvent.change(once, { target: { value: "" } });
    fireEvent.change(extra, { target: { value: "55.01" } });
    await waitFor(() => expect(screen.getByTestId("chart-line-what_if").getAttribute("d")).not.toBe(firstPath));
    expect(screen.getByTestId("chart-line-scheduled")).toBe(scheduleLine);
    expect(screen.getByTestId("chart-line-scheduled-interest")).toBe(scheduleInterest);
    expect(scheduleLine).toHaveAttribute("d", originalPath);
    expect(chart.querySelector(".chart-reveal")).toBe(reveal);
    expect([...chart.querySelectorAll(".chart-reveal")][1]).not.toBe(firstScenarioReveal);
    expect(screen.getByTestId("chart-end-required")).toHaveClass("chart-pop");
    expect(screen.getByTestId("chart-end-what_if")).not.toHaveClass("chart-pop");
    expect(apiMock.PUT).not.toHaveBeenCalled();
    expect(apiMock.POST).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Clear" }));
    expect(extra).toHaveValue("");
    expect(screen.queryByTestId("chart-line-what_if")).not.toBeInTheDocument();
    expect(comparison.queryByRole("rowheader", { name: "What-if" })).not.toBeInTheDocument();
    fireEvent.change(extra, { target: { value: "65.01" } });
    expect(await screen.findByTestId("chart-line-what_if")).toBeInTheDocument();
    await user.click(screen.getByRole("link", { name: "Open checking" }));
    await user.click(screen.getByRole("link", { name: "Open mortgage" }));
    expect(await screen.findByLabelText("Extra each payment")).toHaveValue("");
    expect(screen.queryByTestId("chart-line-what_if")).not.toBeInTheDocument();
  });

  it("withholds the previous scenario during the debounce and a slow replacement request", async () => {
    routes();
    let finish!: (reply: Reply) => void;
    const replacement = new Promise<Reply>((resolve) => { finish = resolve; });
    mockApi({
      "GET /accounts/{account_id}/payoff": ({ params }) => {
        if (params?.query?.extra === "1000.00") return replacement;
        return ok(params?.query?.extra ? scenario : payoff);
      },
    });
    renderAccount();
    const extra = await screen.findByLabelText("Extra each payment");
    fireEvent.change(extra, { target: { value: "100.00" } });
    expect(await screen.findByTestId("chart-line-what_if")).toBeInTheDocument();
    const comparison = within(screen.getByRole("region", { name: "Payoff comparison" }));
    fireEvent.change(extra, { target: { value: "1000.00" } });
    expect(screen.queryByTestId("chart-line-what_if")).not.toBeInTheDocument();
    expect(comparison.queryByRole("rowheader", { name: "What-if" })).not.toBeInTheDocument();
    expect(screen.getByText("Updating what-if…")).toBeVisible();
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/accounts/{account_id}/payoff", expect.objectContaining({
      params: { path: { account_id: loan.id }, query: { extra: "1000.00" } },
    })));
    expect(screen.queryByTestId("chart-line-what_if")).not.toBeInTheDocument();
    expect(screen.getByText("Updating what-if…")).toBeVisible();
    await act(async () => finish(ok({ ...scenario, what_if: { ...scenario.what_if!, months_sooner: 18 } })));
    expect(await screen.findByText(/1 year 6 months sooner than your schedule/)).toBeVisible();
    expect(screen.queryByText("Updating what-if…")).not.toBeInTheDocument();
  });

  it("uses the scenario snapshot for the Loan and Recorded figures while the what-if is shown", async () => {
    routes();
    const updatedInterest = "102480.76";
    mockApi({
      "GET /accounts/{account_id}/payoff": ({ params }) => ok(params?.query?.extra ? {
        ...scenario,
        interest_paid_to_date: updatedInterest,
        history: [...scenario.history.slice(0, -1), { ...scenario.history.at(-1)!, cumulative_interest: updatedInterest }],
      } : payoff),
    });
    const { user } = renderAccount();
    const loanCard = within(await screen.findByRole("region", { name: "Loan" }));
    const payoffCard = within(await screen.findByRole("region", { name: "Payoff" }));
    expect(loanCard.getByText("$102,470.76")).toBeInTheDocument();
    fireEvent.change(payoffCard.getByLabelText("Extra each payment"), { target: { value: "125.00" } });
    expect(await loanCard.findByText("$102,480.76")).toBeInTheDocument();
    const chart = payoffCard.getByRole("img");
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    fireEvent.keyDown(chart, { key: "ArrowRight" });
    expect(payoffCard.getByTestId("chart-day-card")).toHaveTextContent("$102,480.76");
    await user.click(payoffCard.getByRole("button", { name: "Clear" }));
    expect(loanCard.getByText("$102,470.76")).toBeInTheDocument();
  });

  it("fits an adjustable scenario outside the baseline bounds and makes its payoff selectable", async () => {
    const adjustable = { ...payoff, rate_type: "adjustable" } satisfies typeof payoff;
    routes(terms, adjustable);
    mockApi({
      "GET /accounts/{account_id}/payoff": ({ params }) => ok(params?.query?.rate ? {
        ...adjustable,
        what_if: { ...scenario.what_if!, rate: "15.0000", once_amount: null, once_on: null, recast: false },
        comparison: [...payoff.comparison, { ...scenario.comparison[2], projected_payoff_on: "2059-12-01" }],
        curves: { ...payoff.curves, what_if: {
          ...scenario.curves.what_if!,
          projected_payoff_on: "2059-12-01",
          points: [
            scenario.curves.what_if!.points[0],
            { date: "2037-01-01", balance_owed: "640000.00", cumulative_interest: "700000.00" },
            { date: "2059-12-01", balance_owed: "0.00", cumulative_interest: "998765.00" },
          ],
        } },
      } : adjustable),
    });
    renderAccount();
    const rate = await screen.findByLabelText("Rate from next change (%)");
    const ids = ["chart-line", "chart-line-required", "chart-line-scheduled", "chart-line-original"];
    const paths = ids.map((id) => screen.getByTestId(id));
    // The chart, not the header's type icon (#1489).
    const chart = paths[0].closest<HTMLElement>('[role="img"]')!;
    const initialReveal = chart.querySelector(".chart-reveal");
    fireEvent.change(rate, { target: { value: "15.0000" } });
    const whatIf = await screen.findByTestId("chart-line-what_if");
    expect(whatIf).toHaveAttribute("clip-path", expect.stringMatching(/-additional-reveal\)$/));
    expect(ids.map((id) => screen.getByTestId(id))).toEqual(paths);
    expect(chart.querySelector(".chart-reveal")).toBe(initialReveal);
    expect(screen.getByTestId("chart-end-what_if-interest")).toBeInTheDocument();
    fireEvent.keyDown(chart, { key: "End" });
    expect(screen.getByTestId("chart-day-card")).toHaveTextContent("Dec 1, 2059");
    expect(screen.getByTestId("chart-day-card")).toHaveTextContent("$998,765.00");
    expect(screen.getByText("Dec 2059")).toBeVisible();
  });

  it.each([true, false])("pairs a recorded balance with its refreshed scenario (success %s)", async (success) => {
    routes();
    let recorded = false;
    let finish!: (reply: Reply) => void;
    const refreshing = new Promise<Reply>((resolve) => { finish = resolve; });
    const opening = { date: payoff.as_of, balance_owed: "380000.00", cumulative_interest: payoff.interest_paid_to_date };
    const afterRecording = (projection: typeof payoff): typeof payoff => ({
      ...projection,
      balance_owed: opening.balance_owed,
      history: [...projection.history.slice(0, -1), opening],
      curves: {
        ...projection.curves,
        required: { ...projection.curves.required, points: [opening, ...projection.curves.required.points.slice(1)] },
        scheduled: { ...projection.curves.scheduled, points: [opening, ...projection.curves.scheduled.points.slice(1)] },
        what_if: projection.curves.what_if && {
          ...projection.curves.what_if,
          points: [opening, ...projection.curves.what_if.points.slice(1)],
        },
      },
    });
    const updated = afterRecording(payoff);
    mockApi({
      "GET /accounts/{account_id}/payoff": ({ params }) => {
        if (params?.query?.extra) return recorded ? refreshing : ok(scenario);
        return ok(recorded ? updated : payoff);
      },
      "POST /accounts/{account_id}/reconcile": () => {
        recorded = true;
        return ok({ adjustment: "41744.72", as_of: payoff.as_of });
      },
    });
    const { user } = renderAccount();
    fireEvent.change(await screen.findByLabelText("Extra each payment"), { target: { value: "100.00" } });
    expect(await screen.findByTestId("chart-line-what_if")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Record balance" }));
    fireEvent.change(screen.getByLabelText("Balance", { exact: true }), { target: { value: "380000.00" } });
    await user.click(screen.getByRole("button", { name: "Save balance" }));
    expect(await screen.findByText(/From the balance on Dec 12, 2026 \(\$380,000\.00\)/)).toBeVisible();
    expect(screen.queryByTestId("chart-line-what_if")).not.toBeInTheDocument();
    expect(screen.queryByRole("rowheader", { name: "What-if" })).not.toBeInTheDocument();
    expect(screen.getByText("Updating what-if…")).toBeVisible();
    await act(async () => finish(success
      ? ok({ ...afterRecording(scenario), what_if: { ...scenario.what_if!, months_sooner: 16 } })
      : fail(503, "Could not refresh this projection.")));
    if (success) {
      expect(await screen.findByTestId("chart-line-what_if")).toBeInTheDocument();
      expect(await screen.findByText(/1 year 4 months sooner than your schedule/)).toBeVisible();
    } else {
      expect(await screen.findByText("Could not refresh this projection.")).toBeVisible();
      expect(screen.queryByTestId("chart-line-what_if")).not.toBeInTheDocument();
      expect(screen.queryByRole("rowheader", { name: "What-if" })).not.toBeInTheDocument();
    }
  });

  it("preserves a reopened terms panel when an old save finishes", async () => {
    routes();
    let stored = terms;
    let finish!: (reply: Reply) => void;
    const saved = new Promise<Reply>((resolve) => { finish = resolve; });
    mockApi({
      "GET /accounts/{account_id}/loan-terms": () => ok(stored),
      "PUT /accounts/{account_id}/loan-terms": () => saved,
    });
    const { user } = renderAccount();
    await user.click(await screen.findByRole("button", { name: "Edit terms" }));
    fireEvent.change(screen.getByLabelText("Original annual rate (%)"), { target: { value: "6.75" } });
    await user.click(screen.getByRole("button", { name: "Save terms" }));
    const oldSave = screen.getByRole("button", { name: "Save terms" });
    expect(oldSave).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Done" }));
    await user.click(screen.getByRole("button", { name: "Edit terms" }));
    expect(await screen.findByText("Saving loan terms…")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Save terms" })).not.toBeInTheDocument();
    stored = { ...terms, annual_rate: "6.7500" };
    await act(async () => finish(ok(stored)));
    expect(await screen.findByLabelText("Original annual rate (%)")).toHaveValue("6.7500");
    expect(screen.getByRole("heading", { name: "Loan terms" })).toBeVisible();
  });

  it("returns to the original loan page after deleting terms", async () => {
    routes();
    let current: typeof terms | null = terms;
    mockApi({
      "GET /accounts/{account_id}/loan-terms": () => ok(current),
      "DELETE /accounts/{account_id}/loan-terms": () => {
        current = null;
        return ok(undefined, 204);
      },
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const { user } = renderAccount();
      await user.click(await screen.findByRole("button", { name: "Edit terms" }));
      await user.click(screen.getByRole("button", { name: "Delete terms" }));
      expect(await screen.findByRole("button", { name: "Add loan terms" })).toBeInTheDocument();
      expect(screen.queryByRole("region", { name: "Payoff" })).not.toBeInTheDocument();
      expect(screen.queryByRole("heading", { name: "Loan terms" })).not.toBeInTheDocument();
    } finally {
      confirm.mockRestore();
    }
  });
});
