"""The pure rules of issue #1186 (``purser.core.matching``): a one-off entry
fits a bank row by exact signed amount inside the entry match window, and
only the only fit both ways is certain (decision 222); a schedule's bank
payee rule (decision 224). No database; synthetic data only.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from purser.core import matching as core_matching

DAY = date(2026, 7, 15)
ACCOUNT = uuid.uuid4()

amounts = st.decimals(
    min_value=Decimal("-9999.99"),
    max_value=Decimal("9999.99"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
).filter(lambda a: a != 0)
windows = st.integers(min_value=0, max_value=core_matching.ENTRY_MATCH_MAX_DAYS)
gaps = st.integers(min_value=-30, max_value=30)


def _row(
    amount: str | Decimal = "-21.00",
    *,
    days: int = 0,
    payee: str = "",
    currency: str = "USD",
    account: uuid.UUID | None = ACCOUNT,
    counterparty: uuid.UUID | None = None,
) -> core_matching.MatchInput:
    return core_matching.MatchInput(
        id=uuid.uuid4(),
        date=DAY + timedelta(days=days),
        amount=Decimal(amount),
        normalized_payee=payee,
        account_id=account,
        currency=currency,
        counterparty_account_id=counterparty,
    )


class TestEntryFits:
    def test_the_same_amount_inside_the_window_fits_whatever_the_payee(self) -> None:
        entry = _row(payee="corner cafe")
        assert core_matching.entry_fits(entry, _row(days=3, payee="sq 0042 crnr cf"), days=5)
        assert core_matching.entry_fits(_row(), _row(days=-2), days=5)  # no payee at all

    def test_a_different_amount_never_fits(self) -> None:
        entry = _row("-21.00")
        assert not core_matching.entry_fits(entry, _row("-21.01"), days=5)
        assert not core_matching.entry_fits(entry, _row("21.00"), days=5)  # the sign counts

    def test_another_currency_or_account_never_fits(self) -> None:
        entry = _row()
        assert not core_matching.entry_fits(entry, _row(currency="CAD"), days=5)
        assert not core_matching.entry_fits(entry, _row(account=uuid.uuid4()), days=5)

    def test_the_window_is_inclusive_and_zero_is_the_same_day(self) -> None:
        entry = _row()
        assert core_matching.entry_fits(entry, _row(days=5), days=5)
        assert not core_matching.entry_fits(entry, _row(days=6), days=5)
        assert core_matching.entry_fits(entry, _row(days=0), days=0)
        assert not core_matching.entry_fits(entry, _row(days=1), days=0)
        assert core_matching.entry_fits(entry, _row(days=-14), days=14)

    def test_a_two_leg_bank_row_fits_only_a_transfer_between_the_same_accounts(self) -> None:
        """A merged or converted transfer is in the pool for expected
        transfers: a flat entry (a purchase) never fits it."""
        savings, card = uuid.uuid4(), uuid.uuid4()
        merged = _row("-200.00", counterparty=savings)
        flat = _row("-200.00")
        transfer = _row("-200.00", counterparty=savings)
        elsewhere = _row("-200.00", counterparty=card)
        assert not core_matching.entry_fits(flat, merged, days=5)
        assert core_matching.entry_fits(transfer, merged, days=5)
        assert not core_matching.entry_fits(elsewhere, merged, days=5)
        # The one-sided bank row of either side still fits a transfer entry.
        assert core_matching.entry_fits(transfer, _row("-200.00"), days=5)

    @given(amount=amounts, gap=gaps, days=windows, same=st.booleans(), flat=st.booleans())
    def test_a_two_leg_row_never_fits_a_flat_entry_or_another_pair_of_accounts(
        self, amount: Decimal, gap: int, days: int, same: bool, flat: bool
    ) -> None:
        there, other = uuid.uuid4(), uuid.uuid4()
        row = _row(amount, days=gap, counterparty=there)
        entry = _row(amount, counterparty=None if flat else (there if same else other))
        fits = core_matching.entry_fits(entry, row, days=days)
        assert fits == (not flat and same and abs(gap) <= days)

    @given(amount=amounts, other=amounts, gap=gaps, days=windows)
    def test_a_fit_is_exactly_the_amount_and_the_window(
        self, amount: Decimal, other: Decimal, gap: int, days: int
    ) -> None:
        entry = _row(amount)
        assert core_matching.entry_fits(entry, _row(amount, days=gap), days=days) == (
            abs(gap) <= days
        )
        if other != amount:
            assert not core_matching.entry_fits(entry, _row(other, days=gap), days=days)

    @given(amount=amounts, gap=gaps, days=windows, wider=windows)
    def test_a_wider_window_never_loses_a_fit(
        self, amount: Decimal, gap: int, days: int, wider: int
    ) -> None:
        entry, row = _row(amount), _row(amount, days=gap)
        if core_matching.entry_fits(entry, row, days=days):
            assert core_matching.entry_fits(entry, row, days=max(days, wider))


class TestEntryMatch:
    def test_no_fit_is_no_match(self) -> None:
        assert core_matching.entry_match(_row(), [], contested=False) is None

    def test_the_only_fit_both_ways_is_certain(self) -> None:
        entry, row = _row(), _row(days=2)
        scored = core_matching.entry_match(entry, [row], contested=False)
        assert scored is not None
        assert (scored.expected_id, scored.candidate_id) == (entry.id, row.id)
        assert scored.tier is core_matching.Tier.AUTO and not scored.ambiguous
        assert (scored.variance, scored.score) == (Decimal(0), 1.0)

    def test_a_row_another_entry_could_claim_is_a_review(self) -> None:
        scored = core_matching.entry_match(_row(), [_row()], contested=True)
        assert scored is not None
        assert scored.tier is core_matching.Tier.PROPOSED and scored.ambiguous
        assert core_matching.review_reason(scored) == "ambiguous"

    def test_two_fits_are_a_review_on_the_nearest_date(self) -> None:
        entry = _row()
        far, near = _row(days=4), _row(days=-1)
        for fits in ([far, near], [near, far]):
            scored = core_matching.entry_match(entry, fits, contested=False)
            assert scored is not None
            assert scored.candidate_id == near.id
            assert scored.tier is core_matching.Tier.PROPOSED and scored.ambiguous

    def test_equally_near_fits_pick_the_lowest_id(self) -> None:
        entry = _row()
        a, b = _row(days=1), _row(days=-1)
        low = min((a, b), key=lambda r: str(r.id))
        for fits in ([a, b], [b, a]):
            scored = core_matching.entry_match(entry, fits, contested=False)
            assert scored is not None and scored.candidate_id == low.id

    def test_the_same_row_seen_twice_is_one_fit(self) -> None:
        """A two-leg entry can meet one merged transfer through both of its
        accounts: still the only fit."""
        entry, row = _row(), _row()
        scored = core_matching.entry_match(entry, [row, row], contested=False)
        assert scored is not None and scored.tier is core_matching.Tier.AUTO

    @given(
        count=st.integers(min_value=1, max_value=6),
        contested=st.booleans(),
        data=st.data(),
    )
    def test_certain_exactly_when_one_fit_and_not_contested(
        self, count: int, contested: bool, data: st.DataObject
    ) -> None:
        entry = _row()
        fits = [_row(days=data.draw(st.integers(-5, 5))) for _ in range(count)]
        scored = core_matching.entry_match(entry, fits, contested=contested)
        assert scored is not None
        sole = count == 1 and not contested
        assert (scored.tier is core_matching.Tier.AUTO) == sole
        assert scored.ambiguous == (not sole)
        assert scored.variance == 0
        # The chosen fit is one of them, and none is nearer in date.
        assert scored.candidate_id in {f.id for f in fits}
        gaps = {f.id: abs((f.date - entry.date).days) for f in fits}
        assert gaps[scored.candidate_id] == min(gaps.values())
        # The order the fits were found in never changes the answer.
        assert core_matching.entry_match(entry, fits[::-1], contested=contested) == scored


def _passes(
    mode: str, *texts: str | core_matching.BankText, payee: str | None, description: str | None
) -> bool:
    wanted = tuple(t if not isinstance(t, str) else core_matching.BankText(t) for t in texts)
    return core_matching.payee_rule_passes(
        core_matching.PayeeRule(mode, wanted), payee=payee, description=description
    )


class TestPayeeRule:
    def test_equals_is_the_normalized_payee_or_description(self) -> None:
        assert _passes("equals", "City Power Co.", payee="CITY POWER CO", description=None)
        assert _passes("equals", "city power co", payee="Utility", description="CITY  POWER, CO")
        assert not _passes("equals", "City Power", payee="CITY POWER CO", description="ACH DEBIT")

    def test_contains_is_a_whole_word_run_in_either(self) -> None:
        assert _passes("contains", "city power", payee="ACH CITY POWER CO 0042", description=None)
        assert _passes("contains", "POWER CO", payee=None, description="ach debit city power co")
        # Token boundaries: a word inside a word is not a match.
        assert not _passes("contains", "ridge", payee="BRIDGE TOLL", description="BRIDGE TOLL")
        assert not _passes("contains", "power co", payee="CITY POWER CORP", description=None)

    def test_any_listed_text_is_enough(self) -> None:
        texts = ("city power", "cty pwr")
        assert _passes("contains", *texts, payee=None, description="CITY POWER 0042")
        assert _passes("contains", *texts, payee=None, description="AUTOPAY CTY PWR")
        assert not _passes("contains", *texts, payee=None, description="CITY WATER")

    def test_an_empty_text_or_an_empty_row_passes_nothing(self) -> None:
        assert not _passes("contains", " -- ", payee="CITY POWER CO", description="x")
        assert not _passes("equals", "city power co", payee=None, description=None)
        assert not _passes("contains", "city", payee="", description="")
        assert not _passes("contains", payee="CITY POWER CO", description="x")

    @given(
        words=st.lists(st.sampled_from(["city", "power", "co", "ach", "0042"]), min_size=1),
        start=st.integers(min_value=0, max_value=4),
        length=st.integers(min_value=1, max_value=5),
    )
    def test_every_run_of_whole_words_is_contained_and_equals_implies_contains(
        self, words: list[str], start: int, length: int
    ) -> None:
        text = " ".join(words)
        run = " ".join(words[start : start + length])
        if run:
            assert _passes("contains", run.upper(), payee=text, description=None)
        assert _passes("equals", text.upper(), payee=None, description=text)
        assert _passes("contains", text, payee=None, description=text)


class TestPayeeAgreed:
    def _pair(self, *, agreed: bool) -> core_matching.Scored:
        occurrence = _row("-80.00", payee="city power")
        bank = core_matching.MatchInput(
            id=uuid.uuid4(),
            date=DAY + timedelta(days=1),
            amount=Decimal("-80.00"),
            normalized_payee="ach debit 0042 cpc",
            account_id=ACCOUNT,
            payee_agreed=agreed,
        )
        return core_matching.score(occurrence, bank)

    def test_a_row_that_passed_the_rule_agrees_on_who(self) -> None:
        plain, agreed = self._pair(agreed=False), self._pair(agreed=True)
        assert agreed.score > plain.score
        # The score orders; it never decides.
        assert plain.tier is agreed.tier is core_matching.Tier.NONE

    def test_it_never_makes_an_incompatible_pair_viable(self) -> None:
        occurrence = _row("-80.00", payee="city power")
        refund = core_matching.MatchInput(
            id=uuid.uuid4(),
            date=DAY,
            amount=Decimal("80.00"),
            normalized_payee="",
            account_id=ACCOUNT,
            payee_agreed=True,
        )
        assert core_matching.score(occurrence, refund).tier is core_matching.Tier.NONE
