---
title: Investment performance
description: How Purser works out what your investments earned apart from the money you put in, what counts as money added, and when a figure is left unknown.
---

Purser's performance figures answer one question: what did your investments
earn, apart from the money you put in? It works them out on the server from
the ledger, for all your investment accounts, an account group (Brokerage,
Retirement, Other), a tax type, one account, a holding or a lot, over any
period. The `investment_performance` tool and
`GET /investments/performance` return the same figures, so an agent never does
the arithmetic. The design is in [DESIGN.md](https://github.com/mlamoure/purser/blob/main/DESIGN.md)
(decisions 322 to 325, 342 to 346 and 374).

## The figures

- **Your gain**: the value at the end, less the value at the start, less the
  money you added (net of withdrawals) and the value of accounts that joined
  or left tracking.
- **Your return**: money-weighted, so it counts when you added money. For a
  period up to a year it is the return over the whole period; after a year it
  is a yearly rate.
- **Investment return**: time-weighted, the investments alone, chained day by
  day. It is what the Growth % chart draws.
- **The benchmark**: an index fund given the same dated deposits and
  withdrawals as you, dividends included, so the comparison is like with like.
  An index on EODHD's `INDX` exchange has no dividends and is labelled "price
  only".
- **Where the change came from**: the value at the start, money added, market
  gain, dividends and other income, fees, the value at the end. The rows add up
  to the cent.

## What counts as money added

Money added is money that enters or leaves the investment accounts in view:
transfers, paycheck contributions, employer match, gifts, retirement
rollovers, and withdrawals, including spending straight from the account. A
transfer between two accounts in view nets out.

Everything else on the account is return: dividends, interest, capital-gain
distributions, return of capital and any other income category; fees;
trades; balance true-ups; reconciliation adjustments; and rows with no
category yet. Every income category counts as return except salary, employer
contributions, gifts and retirement income, which mean money from outside.
This is how Quicken's return figures count it, so a reinvested distribution
never reads as a loss.

Shares that arrive or leave without cash count as money added at that day's
value: a vest, a buy funded from outside, shares withheld for tax, a transfer
of shares out, and a share count you enter by hand. So a vest is never a gain.
A Quicken import records Shares Added and Shares Removed as such shares; the
rest of a day's change in its share count is a trade.

An account joins on the first day Purser has a value for it; for an account
whose holdings come from your bank, that is the first holdings snapshot.
Nothing is back-cast. When an account closes, its value leaves on that day.
An account's own figures, and its row when the figures are broken down by
account or tax type, cover only the days it was tracked in the period: from
the day it joined to the day before it closed. So an account opened three
months ago shows its three-month return, not that return spread over a year.
A holding's return works the same way: one bought partway through the period
is measured from the first day you held it, and one sold out from the day it
was sold.

## Cases the ledger cannot tell

- **Rows with no category** count as return. An unmarked buy counted as money
  out would read as an equal fake gain. The figures report how much money in
  and out sits in uncategorized rows; categorizing them makes the figures
  exact.
- **A 401(k) whose contributions arrive on the plan's own feed**: categorize
  them as salary or employer contributions (or link them as transfers), or
  they read as gains.
- **"Funded from outside"** on a purchase (`funded_from: "none"`; in the web
  app, a purchase with **Paid with cash in this account** unticked) is for
  shares that came in without the account's cash. If your bank also shows
  the contribution arriving and the purchase leaving, tick it (funded from
  cash), or the money counts twice.
- **A share count entered by hand** is money added at that day's value, so a
  reinvested dividend entered only as a new count counts as added, not
  earned. Record the dividend and a purchase to count it as return.
- **A fee outside the Fees category** (an advisory fee under Financial
  services, foreign tax withheld) counts as money taken out, not as a fee.
- **Shares that arrive on a bank-connected account with no cash row** (a vest
  in a stock plan account, a transfer of shares in) read as gain: the bank
  sends a higher share count and nothing else. Tracking that account's
  holdings in Purser counts a vest as money added. Share transfers a Plaid
  connection reports count as money added, on the first snapshot that shows
  them.
- **A switch between bank holdings and holdings entered in Purser**: where the
  two counts differ, the step counts as the account joining tracking again,
  not as a gain.

## A holding and a lot

A holding's **gain** (in the Holdings tab's Performance columns, in the
breakdown by holding, and as the **gain on it** in the holding's own figures)
is the change in its value not explained by buying and selling, plus what its
shares **paid out to cash** (dividends): the same thing its return beside the
benchmark measures, so a fund paying dividends at a flat price shows both a
gain and a return. The paid-out amount is also given on its own. Without the
price provider's total-return data, what it paid out is unknown and the gain
is the price's alone. What a holding shows as added is what was put into it
less what was taken out, trades included: a purchase with the account's own
cash counts there, though for the account it is no money added. A purchase
paid from the account's cash, or a sale paid into it, entered with its price
counts at what was paid or received, fees included, so shares bought below the market (an employee stock purchase
discount, say) show the difference as the holding's gain; shares that came
in or left without the account's cash, and a share count with no price, count
at that day's close. On a
bank-connected account the paid-out figure also carries the difference between
your bank's prices and market closes, and the market's moves while your bank's
figures stood still: when the bank sends new shares after a few stale days,
only the new shares at that day's price count as money added. The security's own return is its total
return from the price provider.

A holding's chart has three views. **Price** draws the security's close in
effect each day. **Growth %** draws the security's own total return since the
period opened, dividends included, beside each benchmark's, not your
holding's, which leaves dividends in the account's cash. Up to a year it ends
on the security's return; past a year that return is a yearly rate while the
line shows the whole growth. **My value** draws what your shares were worth. The benchmark
beside the security's return is the benchmark's own total return over the
same days, with the points by which the security beat or trailed it.

A lot shows its **unrealized gain** in dollars (price against its tax basis)
and its **total return**: its cost grown with the security's total return,
dividends included, since it was acquired. The two can differ: a lot can be
below its basis and still have earned a positive total return. Each lot's
return, and the benchmark's beside it, covers the lot's own days: from its
purchase to today, or to its sale for a lot already sold.

## By asset class

Broken down by asset class, each holding counts in each class by its mix:
a fund that is 54% US stocks and 46% international stocks puts 54% of its
value, of what was put into it and of its gain in US stocks, and the rest in
international stocks. A holding whose mix is not set counts in Unclassified.
Each class's return is figured on its share of the holdings' money in and
out, so a class that holds one fund has that fund's return. The **Cash** row carries
the account cash and everything else the holdings do not carry (interest,
fees, corrections), as the breakdown by holding's "Cash and other" row does,
so the rows add up to the total. It has no return of its own. The mixes are
today's, applied to the whole period.

## Your target mix as a benchmark

When you have set a target mix for a scope (all accounts, an account group or
one account), you can compare the scope with **Your target mix**: the
benchmark `mix:target`. It holds one fund per asset class your target gives a
weight, at that weight, and puts it back to those weights on every price date.
With a target of 60% US stocks and 40% bonds it is 60% VTI and 40% BND. It gets
the same dated deposits and withdrawals as you, dividends included, like any
benchmark.

- **Today's target for the whole period.** Purser keeps no history of your
  target, so the blend applies the target you have today to every day of the
  period. Every answer says so.
- **The scope only.** The target describes the whole scope, so the rows of a
  breakdown, the Holdings tab's Performance columns, a holding and a lot have
  no comparison against it.
- **The class funds** are an admin setting: VTI for US stocks, VXUS for
  international stocks, BND for bonds, BIL for cash and VNQ for real estate,
  none for commodities, crypto and other. An admin can change them
  (`PURSER_PRICE_CLASS_BENCHMARKS`, or `price_class_benchmarks` through
  `PUT /config`). The price job fetches the funds of the classes a target
  weights.
- It starts on the latest day, up to ten days before the period opens, on
  which every fund has a close, so a period opening on a weekend still has a
  starting value. It is known up to its slowest fund's newest close, and it is
  "price only" when one of its funds is an index.

## When a figure is unknown

Purser never guesses. A figure it cannot work out is empty with a reason:
`nothing_invested`, `no_rate`, `value_wiped_out`, `no_value`,
`no_total_return` (the price provider has no total-return data for a day
needed), `no_basis`, `no_provider`, `pending` (a benchmark not fetched yet),
`no_closes`, and for your target mix `no_target` (the scope has no target),
`no_class_benchmark` (a class your target weights has no fund) or `scope_only`
(a row, a holding or a lot: your target mix compares the whole scope).
