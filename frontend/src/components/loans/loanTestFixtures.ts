import type { PayoffCurve, PayoffOut, TermsOut } from "../../lib/loanTypes";

export const terms: TermsOut = {
  account_id: "loan-1",
  kind: "mortgage",
  original_amount: "450000.0000",
  started_on: "2023-03-24",
  term_months: 360,
  first_payment_on: "2023-05-01",
  payment_frequency: "monthly",
  interest_method: "monthly",
  annual_rate: "6.3750",
  required_payment: "2807.4100",
  initial_required_payment: "2807.4100",
  interest_category_id: "cat-interest",
  interest_only_until: null,
  balloon_on: null,
  adjustable: null,
  rates: [{ effective_on: "2023-03-24", annual_rate: "6.3750", payment: "2807.4100", note: null }],
};

const asOf = "2026-12-12";

const curve = (date: string, interest: string, total: string): PayoffCurve => ({
  points: [
    { date: asOf, balance_owed: "421744.72", cumulative_interest: "102470.76" },
    { date: "2027-01-31", balance_owed: "420500.00", cumulative_interest: "104711.28" },
    { date, balance_owed: "0.00", cumulative_interest: total },
  ],
  projected_payoff_on: date,
  interest_still_to_pay: interest,
  balance_grows: false,
  balloon: null,
});

export const payoff: PayoffOut = {
  account_id: "loan-1",
  currency: "USD",
  as_of: asOf,
  balance_owed: "421744.72",
  kind: terms.kind,
  started_on: terms.started_on,
  term_months: terms.term_months,
  payment_frequency: terms.payment_frequency,
  rate_type: "fixed",
  current_annual_rate: terms.annual_rate,
  secured_by: { id: "property-1", name: "Example home" },
  scheduled_payment: "3107.41",
  scheduled_on: "2027-01-01",
  scheduled_cadence: "monthly",
  required_payment: "2807.4100",
  next_due_on: "2027-01-01",
  next_due_amount: "2807.4100",
  interest_only_until: null,
  balloon_on: null,
  next_rate_change_on: null,
  assumes_no_draws: false,
  year: 2026,
  interest_paid_to_date: "102470.76",
  interest_paid_ytd: "27236.71",
  interest_still_to_pay: "326969.99",
  lifetime_interest_saved: "131000",
  projected_payoff_on: "2047-01-01",
  original_payoff_on: "2053-05-01",
  caps_payoff_on: null,
  has_payment_schedule: true,
  history: [
    { date: "2026-10-31", balance_owed: "425000.00", cumulative_interest: "97968.54" },
    { date: "2026-11-30", balance_owed: "424000.00", cumulative_interest: "100218.26" },
    { date: asOf, balance_owed: "421744.72", cumulative_interest: "102470.76" },
  ],
  curves: {
    required: curve("2052-02-01", "425946.19", "528416.95"),
    scheduled: curve("2047-01-01", "326969.99", "429440.75"),
    original: {
      ...curve("2053-05-01", "560672.48", "560672.48"),
      points: [
        { date: terms.started_on, balance_owed: "450000.00", cumulative_interest: "0.00" },
        { date: "2026-10-31", balance_owed: "431000.00", cumulative_interest: "84500.00" },
        { date: "2026-11-30", balance_owed: "430000.00", cumulative_interest: "86800.00" },
        { date: "2053-05-01", balance_owed: "0.00", cumulative_interest: "560672.48" },
      ],
    },
    what_if: null,
  },
  comparison: [
    { kind: "required", balance_grows: false, paid_per_period: "2807.41", projected_payoff_on: "2052-02-01", interest_still_to_pay: "425946.19", months_sooner: null, interest_less: null },
    { kind: "scheduled", balance_grows: false, paid_per_period: "3107.41", projected_payoff_on: "2047-01-01", interest_still_to_pay: "326969.99", months_sooner: 61, interest_less: "98976.20" },
  ],
  what_if: null,
};

export const scenario: PayoffOut = {
  ...payoff,
  curves: { ...payoff.curves, what_if: curve("2046-02-01", "302622.45", "405093.21") },
  comparison: [
    ...payoff.comparison,
    { kind: "what_if", balance_grows: false, paid_per_period: "3107.41", projected_payoff_on: "2046-02-01", interest_still_to_pay: "302622.45", months_sooner: 72, interest_less: "123323.74" },
  ],
  what_if: {
    extra: "0",
    once_amount: "10000.00",
    once_on: "2027-03-01",
    recast: true,
    rate: null,
    months_sooner: 11,
    interest_less: "24347.54",
  },
};
