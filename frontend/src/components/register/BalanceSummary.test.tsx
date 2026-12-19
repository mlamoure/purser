import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ComponentProps } from "react";
import type { components } from "../../api/schema";
import { mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { focusTip } from "../../test/tooltip";
import { BalanceSummary, NotClearedTotal } from "./BalanceSummary";

type Snapshot = components["schemas"]["BankSnapshot"];
type Comparison = components["schemas"]["BankComparison"];

const comparison = (over: Partial<Comparison> = {}): Comparison => ({
  ledger_cutoff: "today",
  purser_balance: "4104.42",
  cleared_balance: "4192.82",
  posted_balance: "4104.42",
  pending_inclusive_balance: "4104.42",
  ledger_balance: "4104.42",
  basis: "pending_inclusive",
  basis_learned: "pending_inclusive",
  basis_pinned: false,
  matches_either_basis: false,
  difference: "-88.40",
  unexplained_difference: "0",
  not_cleared_count: 2,
  not_cleared_total: "-88.40",
  uncleared_count: 2,
  uncleared_total: "-88.40",
  pending_at_bank_count: 0,
  pending_at_bank_total: "0",
  ...over,
});

function snapshot(over: Partial<Snapshot> = {}): Snapshot {
  return {
    status: "ok",
    kind: "latest",
    available_balance_status: "reported",
    time_precision: "timestamp",
    source: "simplefin",
    balance: "4192.82",
    available_balance: "4010.00",
    balance_at: "2026-12-11T11:02:00Z",
    balance_date: "2026-12-11",
    freshness: "fresh",
    comparison: comparison(),
    ...over,
  };
}

function show(value: Snapshot, selected = false, cardSettings: Partial<ComponentProps<typeof BalanceSummary>> = {}) {
  mockApi({ "GET /clock": ok({ ledger_today: "2026-12-11", timezone: "America/New_York" }) });
  return renderWithProviders(
    <>
      <BalanceSummary snapshot={value} currency="USD" href="?status=unmatched" onNavigate={() => {}} selected={selected} {...cardSettings} />
      <NotClearedTotal snapshot={value} currency="USD" filtered={false} />
    </>,
  );
}

describe("account balance summary", () => {
  it("uses the dated Purser figure for credit remaining on a manual card", () => {
    show(snapshot({ status: "not_connected", comparison: null, available_balance: null }), false, {
      card: true, manualBalance: "-8438.40", creditLimit: "10000.0000",
    });
    expect(screen.getByText("-$8,438.40")).toBeVisible();
    expect(screen.getByText("Credit remaining $1,561.60 of $10,000")).toBeVisible();
  });

  it("keeps an exact sub-cent excess visible in red", () => {
    show(snapshot({ comparison: comparison({ purser_balance: "-10000.0001" }) }), false, {
      card: true, creditLimit: "10000.00",
    });
    expect(screen.getByText("$0.0001 over your limit")).toHaveClass("text-destructive");
  });

  it.each([["CAD", "CA$0.00"], [null, "0.00"]])(
    "shows reported zero available credit with an unavailable online balance and currency %s",
    async (currency, amount) => {
      show(snapshot({
        balance: null, comparison: null, currency, available_balance: "0.00",
        register_balance: comparison({ purser_balance: "-8438.40" }),
      }), false, { card: true });
      const trigger = screen.getByText("Online balance").parentElement!;
      expect(trigger).toHaveTextContent(`Available credit (from the bank) ${amount}`);
      const tip = await focusTip(trigger);
      expect(tip).toHaveTextContent("Available credit (from the bank)");
      expect(tip).toHaveTextContent(amount);
      expect(screen.queryByText(/Credit remaining/)).toBeNull();
    },
  );

  it("shows the shortcut and a count and sum when the not-cleared total equals the difference", () => {
    show(snapshot());
    const band = screen.getByRole("region", { name: "Balance summary" });
    expect(within(band).getByRole("link", { name: "2 not cleared · -$88.40" })).toHaveAttribute("href", "/?status=unmatched");
    expect(within(band).queryByText(/Difference/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("Not cleared total")).toHaveTextContent(/^2 transactions-\$88\.40$/);
  });

  it("shows the full difference beside the highlighted shortcut when the totals differ", () => {
    show(snapshot({
      balance: "4207.18",
      comparison: comparison({ difference: "-102.76", unexplained_difference: "-14.36" }),
    }), true);
    const shortcut = screen.getByRole("link", { name: "2 not cleared · -$88.40" });
    expect(shortcut).toHaveAttribute("aria-current", "true");
    expect(shortcut).toHaveClass("border-primary");
    expect(shortcut.querySelector("svg")).toHaveClass("lucide-arrow-right");
    const difference = screen.getByText("Difference -$102.76");
    expect(difference).toHaveClass("text-muted-foreground");
    expect(difference.closest("a, button, [tabindex]")).toBeNull();
    expect(screen.getByLabelText("Not cleared total")).toHaveTextContent(/^2 transactions-\$88\.40$/);
  });

  it.each([
    ["-10", "-30", "20", "-$10.00", "-$30.00"],
    ["10", "30", "-20", "+$10.00", "$30.00"],
  ])("keeps the signs for offsetting amounts (%s)", (difference, movements, unexplained, diffText, movementText) => {
    show(snapshot({
      comparison: comparison({
        difference, not_cleared_total: movements, unexplained_difference: unexplained,
      }),
    }));
    expect(screen.getByRole("link", { name: `2 not cleared · ${movementText}` })).toBeVisible();
    expect(screen.getByText(`Difference ${diffText}`)).toBeVisible();
  });

  it("shows Same when the balances equal and there are no not-cleared transactions", () => {
    show(snapshot({
      comparison: comparison({ difference: "0", not_cleared_count: 0, not_cleared_total: "0" }),
    }));
    expect(screen.getByText("Same")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it.each([["14.36", "$14.36"], ["-0.0001", "-$0.0001"]])(
    "shows the full difference as a neutral pill when nothing is not cleared (%s)",
    (amount, formatted) => {
      show(snapshot({
        comparison: comparison({
          difference: amount, unexplained_difference: amount, not_cleared_count: 0, not_cleared_total: "0",
        }),
      }));
      const pill = screen.getByText(`Difference ${formatted}`);
      expect(pill).toHaveClass("rounded-full", "text-muted-foreground");
      expect(pill.closest("a, button, [tabindex]")).toBeNull();
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
    },
  );

  it("shows an investment account's cash and its holdings at the bank's values", async () => {
    show(snapshot({
      balance: "1500.00",
      comparison: comparison({
        purser_balance: "1500.00", cleared_balance: "1500.00", difference: "0",
        unexplained_difference: "0", not_cleared_count: 0, not_cleared_total: "0",
        uncleared_count: 0, uncleared_total: "0", cash_balance: "500.00", holdings_value: "1000.00",
      }),
    }));
    expect(screen.getByText("Same")).toBeInTheDocument();
    expect(screen.getByText("Purser balance at the bank's values")).toBeVisible();
    expect(screen.getByText("cash $500.00 + holdings $1,000.00")).toBeVisible();
    const tip = await focusTip(screen.getByText("Purser balance at the bank's values").parentElement!);
    expect(tip).toHaveTextContent("Cash$500.00");
    expect(tip).toHaveTextContent("Holdings at the bank's values$1,000.00");
  });

  it("keeps the Online balance date and tooltip figures without repeating sync information", async () => {
    show(snapshot({ fetched_at: "2026-12-11T12:02:00Z" }));
    const trigger = screen.getByText("Online balance").parentElement!;
    expect(within(trigger).getByText("as of Dec 11")).toBeVisible();
    await waitFor(() => {
      expect(trigger).toHaveTextContent("As of Dec 11, 2026, 6:02 AM. Available balance $4,010.00.");
    });
    expect(trigger).not.toHaveTextContent(/SimpleFIN|last sync|ago/);
    const tip = await focusTip(trigger);
    expect(tip).toHaveTextContent("The bank reported$4,192.82");
    expect(tip).toHaveTextContent("As ofDec 11, 2026, 6:02 AM");
    expect(tip).toHaveTextContent("Available balance$4,010.00");
    expect(tip).not.toHaveTextContent(/SimpleFIN|last sync|ago/);
  });

  it("shows the stale date with its age and skips the comparison", () => {
    show(snapshot({
      balance_at: null,
      balance_date: "2026-11-29",
      freshness: "stale",
      age_days: 12,
      comparison: comparison({
        difference: "-102.76", unexplained_difference: "-14.36",
      }),
    }));
    expect(screen.getByText("not compared")).toBeInTheDocument();
    expect(screen.getByText("as of Nov 29, 12 days ago")).toHaveClass("text-warning");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByText(/Difference/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("Not cleared total")).toHaveTextContent(/^2 transactions-\$88\.40$/);
  });

  it("shows the Purser breakdown without an online report, including pending rows with a net of zero", () => {
    show(snapshot({
      balance: null,
      comparison: null,
      register_balance: comparison({ pending_at_bank_count: 2, pending_at_bank_total: "0" }),
    }));
    const band = screen.getByRole("region", { name: "Balance summary" });
    expect(within(band).getByText("The bank sent no balance to compare")).toBeVisible();
    expect(within(band).getByText(/Pending at the bank \$0.00/)).toBeInTheDocument();
    expect(within(band).queryByText("Online balance")).not.toBeInTheDocument();
  });
});
