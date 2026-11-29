"""When a fixed amount has a new price (issue #715, DESIGN decision 146). Pure.

A fixed-amount schedule's bank row can differ from its amount for a one-off
reason (a prorated month, a refund netted in, a fee) or because the price
changed. A difference *counts* when it reaches the smaller of an amount and a
percent of the scheduled amount, which leaves cents of currency or rounding
wobble alone. It is a *price change* once the latest ``confirm_after`` charges
all count and agree with each other, so a single odd charge stays a variance.
"""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Threshold:
    min_amount: Decimal = Decimal("1.00")
    min_percent: Decimal = Decimal("2")

    def limit(self, scheduled: Decimal) -> Decimal:
        """The smallest difference that counts against ``scheduled``."""
        return min(self.min_amount, abs(scheduled) * self.min_percent / 100)


def counts(scheduled: Decimal, posted: Decimal, threshold: Threshold) -> bool:
    """Whether ``posted`` differs from ``scheduled`` by enough to count as a
    different amount: a nonzero difference of at least the threshold."""
    difference = abs(posted - scheduled)
    return difference > 0 and difference >= threshold.limit(scheduled)


@dataclass(frozen=True)
class Charge:
    """One settled occurrence, newest first in the lists below: what the
    bank posted, and whether a person already knew the amount (the
    occurrence was overridden, or a statement was recorded for it)."""

    amount: Decimal
    known: bool = False


def new_price(
    scheduled: Decimal,
    charges: list[Charge],
    *,
    threshold: Threshold,
    confirm_after: int,
) -> Decimal | None:
    """The new price when the latest ``confirm_after`` charges (``charges``
    newest first) all differ from ``scheduled`` and agree with the newest,
    else None. The oldest charge a schedule ever had is never one of them —
    a schedule's first month is often prorated — and neither is a charge
    whose amount a person already knew."""
    if confirm_after < 1 or len(charges) <= confirm_after:
        return None
    latest = charges[:confirm_after]
    newest = latest[0].amount
    if any(c.known for c in latest):
        return None
    if not all(counts(scheduled, c.amount, threshold) for c in latest):
        return None
    if any(counts(newest, c.amount, threshold) for c in latest[1:]):
        return None
    return newest
