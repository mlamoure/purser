---
title: Track a mortgage or loan
description: Record loan terms, follow interest paid and compare payoff scenarios.
---

Open a loan account and choose **Account options**, then **Loan terms…** in
the Purser UI. Use the original amount, start date, term and interest rate
from your closing disclosure or statement. You can supply the first due
date, payment frequency and required principal-and-interest payment.
Leave the payment blank to have Purser work it out.

Choose how the loan charges interest. Monthly interest uses the balance
and nominal rate, daily simple interest uses the days elapsed, and the
Canadian option uses semi-annual compounding. Enter any interest-only
period or balloon date shown in the terms. For an adjustable loan, enter
the change dates and caps, then record rate changes when you have them.
You can enter a future change with its effective date. If you leave the
payment blank on that change, Purser recalculates it over the installments
left. For a temporary buydown, choose **+ Rate change** for each step
and enter its effective date and rate.

Choose an expense category used only for this loan's interest. Interest
paid to date adds the category's postings through today to estimates from
the original schedule. The first posting covers the most recent due date on
or before it, so estimates stop before that installment. With no postings,
estimates cover installments due before today. The year-to-date figure
uses the category's postings through today.

The **Loan** card shows interest paid, interest still to pay, and the
projected payoff. **Edit terms** opens the same form as **Loan terms…**.
Use **+ Rate change** after saving the initial terms. **Record balance**
and **Change balance** still write to the register as usual.

To record a payment yourself, enter it as a transfer or a split on the
account that pays it, or with **Add transaction** on the loan. On a loan with
a bank connection the payment counts at once and stays pending: some lenders
send a transaction of their own for it, which then takes its place, and some send only
the balance. This also applies when you or your agent ask to create a posted
transaction on a connected loan or property. A future entry stays expected
until its date. Each sync brings the loan to the balance your lender reports, so a payment the
lender has booked is counted once.

If a sync still brings the old balance, because the lender has not booked the
payment yet, the loan goes back to that balance. Your payment stays in the
register, with a row labelled **Balance the lender reported** that takes its
amount off again. Once the lender books the payment, a second such row
cancels the first.

## Compare your payments

The **Payoff** chart shows the loan's balance and cumulative interest in
separate color families on the same currency scale, with values marked
along it in round steps. Recorded interest reaches **Interest paid to
date** at **Today**. The projected interest lines start there and add each
scenario's future interest. The **Original schedule** lines show the
balance and the interest the loan would have had on its original terms,
from its start to its original payoff, so you can compare what you have
paid with what would have been.

Point at a date, tap it, or use the arrow keys to see its balance and
interest. A future date lists every scenario, including an active what-if.
A past date shows the recorded history beside the original schedule.
Select a past month or press Enter on it to open that month in the
register.

**Required payments** projects the loan using the terms. **Your schedule**
uses your payment schedules from **Bills & income**. A transfer into the
loan counts the full transfer. A split counts the loan and interest lines.
Keep escrow, mortgage insurance and fees on separate lines. Both
projections start from the register balance dated today. A payment
already booked for a later date takes effect on that date.

To calculate the principal and interest lines each time a split payment
enters, mark both lines **From the loan's terms** in
[Bills & income](../../how-to/schedules-and-bills/#loan-payment-lines-from-terms).
Their amounts together set your payment toward the loan. The amounts
saved at entry are applied when the occurrence matches a bank transaction.

Try an extra payment amount each period or a dated one-time payment in
**What-if**. **Recast after it** works out a lower required payment over
the original term left. For an adjustable loan, you can try a rate from
the next change. To carry out a change, edit your payment schedule in
**Bills & income**. The what-if saves nothing. **Clear** removes the
scenario from the chart and comparison.

## See how your equity grew

Link the loans on the property's page in the Purser UI. The **Equity** card
shows how much of its current value remains after subtracting what you owe
on the linked loans. The chart shows monthly history up to **Today**.
The lighter portion follows **Your schedule** for loans with terms. For a
loan without terms, it holds the balance dated today. The chart includes
already-booked property changes on their dates and then holds the last value
you recorded.

The breakdown starts with the equity on the first day the property and a
linked loan both had a recorded balance. It adds the net reduction in debt,
changes in value, and money put into the property since that day. The
year-to-date line shows a positive net reduction in debt since the end of
last year, or since the first common day if that came later. A draw raises
debt and reduces those paydown figures.

The headline and breakdown follow your live balances, including advance
entries. The chart's **Today** marker and the year-to-date line use balances
dated through today. To link a loan or record an improvement, see
[Track a house or other asset](../hand-valued-assets/#equity-and-the-loans-an-asset-secures).

## From an agent or the API

Ask your agent to use `set_loan_terms` with the terms, then
`record_rate_change` for a lender's new rate. Ask for a payoff comparison
with `loan_payoff`, including any what-if amounts and dates in your
question. REST clients can use `/accounts/{id}/loan-terms` and
`/accounts/{id}/payoff`. Payoff points include `cumulative_interest` as a
decimal string. The original schedule's runs from 0 at the loan's start to
its lifetime interest. Ask
your agent to use `account_equity` to read what
built a property's equity. The REST route `/accounts/{id}/equity` also
returns the chart's series.

The terms predict and the register decides. The loan's register and any
lender balance it tracks keep working as described in
[Balances](../../explanation/balances/#loans).
