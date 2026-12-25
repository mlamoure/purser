"""A schedule's three matching criteria, checked one by one (#1622, DESIGN
§6.1). Pure: no database. Synthetic data only."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from purser.core import criteria, forecasting, ledger
from purser.core.matching import (
    ANYWHERE_MIN_CHARACTERS,
    AmountMatch,
    BankText,
    PayeeRule,
    bank_text_size,
    payee_rule_passes,
)

DUE = date(2031, 3, 15)
EXACT = AmountMatch(mode="exact", amount=None, percent=None, days=3)

# Letters, digits, accents and what a bank puts between words.
TEXT = st.text(alphabet="abcxyzABCÉé0189 -*#/.,", max_size=24)


def _contains(*texts: BankText) -> PayeeRule:
    return PayeeRule("contains", texts)


def _agrees(rule: PayeeRule | None, payee: str | None, bank: str) -> bool:
    return criteria.bank_text_agrees(rule, payee, None, row_payee=None, description=bank)


class TestBankText:
    @given(bank=TEXT, text=TEXT, anywhere=st.booleans())
    def test_case_accents_and_punctuation_never_change_the_answer(
        self, bank: str, text: str, anywhere: bool
    ) -> None:
        plain = _agrees(
            _contains(BankText(ledger.normalize_payee(text), anywhere)),
            None,
            ledger.normalize_payee(bank),
        )
        assert _agrees(_contains(BankText(text, anywhere)), None, bank) == plain
        assert _agrees(_contains(BankText(text.upper(), anywhere)), None, bank.lower()) == plain

    @given(bank=TEXT, text=TEXT)
    def test_a_whole_word_text_is_a_run_of_the_banks_words(self, bank: str, text: str) -> None:
        words = ledger.normalize_payee(bank).split()
        wanted = ledger.normalize_payee(text).split()
        runs = [words[i : i + len(wanted)] for i in range(len(words))]
        assert _agrees(_contains(BankText(text)), None, bank) == (bool(wanted) and wanted in runs)

    @given(bank=TEXT, text=TEXT)
    def test_anywhere_only_adds_agreement_and_only_from_four_characters(
        self, bank: str, text: str
    ) -> None:
        whole = _agrees(_contains(BankText(text)), None, bank)
        inside = _agrees(_contains(BankText(text, anywhere=True)), None, bank)
        assert inside or not whole
        if bank_text_size(text) < ANYWHERE_MIN_CHARACTERS:
            assert inside == whole
        else:
            assert inside == (ledger.normalize_payee(text) in ledger.normalize_payee(bank))

    @given(bank=TEXT, texts=st.lists(st.builds(BankText, TEXT, st.booleans()), max_size=4))
    def test_a_list_agrees_when_any_of_its_texts_does(
        self, bank: str, texts: list[BankText]
    ) -> None:
        each = [payee_rule_passes(_contains(t), payee=None, description=bank) for t in texts]
        assert _agrees(_contains(*texts), None, bank) == any(each)

    @given(bank=TEXT, payee=TEXT)
    def test_automatic_asks_for_the_payees_words(self, bank: str, payee: str) -> None:
        assert _agrees(None, payee, bank) == _agrees(_contains(BankText(payee)), None, bank)

    def test_examples(self) -> None:
        assert _agrees(None, "City Water", "CITY WATER UTIL PMT")
        assert not _agrees(None, "City Water", "CTYWTRUTIL 8841 AUTOPAY")
        assert not _agrees(None, "City Water", "CITY WATERWORKS")
        assert _agrees(_contains(BankText("wtrutil", anywhere=True)), None, "CTYWTRUTIL 8841")
        assert not _agrees(_contains(BankText("wtr", anywhere=True)), None, "CTYWTRUTIL 8841")

    @pytest.mark.parametrize(
        ("bank", "leaves", "arrives"),
        [
            ("EXAMPLECARD ONLINE", True, True),
            ("ACH EXAMPLE CARD 0042", True, True),
            ("PAYMENT THANK YOU", False, True),
            ("CORNER MARKET", False, False),
        ],
    )
    def test_a_transfer_without_a_payee_is_named_by_its_other_account(
        self, bank: str, leaves: bool, arrives: bool
    ) -> None:
        wanted = criteria.Criteria(None, None, EXACT, other_account="Example Card")
        for amount, agrees in ((Decimal("-5.00"), leaves), (Decimal("5.00"), arrives)):
            row = criteria.BankRow(None, bank, amount, DUE)
            for expected in (amount, None):
                found = criteria.check(wanted, expected_amount=expected, due=DUE, row=row)
                assert found.bank_text is agrees

    def test_a_linked_transfer_agrees_by_its_accounts(self) -> None:
        def agrees(rule: PayeeRule | None, linked: bool) -> bool:
            return criteria.bank_text_agrees(
                rule, None, None, row_payee=None, description="ONLINE BANKING", linked=linked
            )

        assert agrees(None, True) and not agrees(None, False)
        assert not agrees(_contains(BankText("card payment")), True)
        assert agrees(_contains(BankText("online")), True)
        assert not agrees(_contains(BankText("online")), False)

    def test_a_bill_whose_payee_is_not_typed_yet_agrees_with_nothing(self) -> None:
        assert not _agrees(None, "", "ONLINE BANKING")

    def test_the_banks_payee_or_its_description_is_enough(self) -> None:
        for row in (("CITY WATER", None), (None, "CITY WATER"), ("OTHER", "ACH CITY WATER")):
            assert criteria.bank_text_agrees(
                None, "City Water", None, row_payee=row[0], description=row[1]
            )


def _option(mode: str, amount: str | None = None, percent: str | None = None) -> AmountMatch:
    return AmountMatch(
        mode=mode,
        amount=Decimal(amount) if amount is not None else None,
        percent=Decimal(percent) if percent is not None else None,
        days=3,
    )


@pytest.mark.parametrize(
    ("option", "bank", "agrees"),
    [
        (_option("exact"), "-86.00", True),
        (_option("exact"), "-86.01", False),
        (_option("within", amount="5.00"), "-91.00", True),
        (_option("within", amount="5.00"), "-91.01", False),
        (_option("within", percent="25"), "-107.50", True),
        (_option("within", percent="25"), "-64.50", True),
        (_option("within", percent="25"), "-107.51", False),
        # Either is enough.
        (_option("within", amount="1.00", percent="25"), "-107.50", True),
        (_option("any"), "-900.00", True),
        # A refund is never the bill.
        (_option("any"), "86.00", False),
        (_option("within", amount="200.00"), "1.00", False),
    ],
)
def test_the_amount(option: AmountMatch, bank: str, agrees: bool) -> None:
    assert criteria.amount_agrees(option, Decimal("-86.00"), Decimal(bank)) is agrees


CENTS = st.integers(min_value=1, max_value=50_000).map(lambda c: Decimal(c) / 100)


@given(
    expected=CENTS,
    bank=CENTS,
    amount=st.none() | CENTS,
    percent=st.none() | st.integers(min_value=1, max_value=100).map(Decimal),
    out=st.booleans(),
)
def test_the_range_is_what_the_amount_accepts(
    expected: Decimal, bank: Decimal, amount: Decimal | None, percent: Decimal | None, out: bool
) -> None:
    assume(amount is not None or percent is not None)  # what a schedule can store
    sign = -1 if out else 1
    expected, bank = sign * expected, sign * bank
    option = AmountMatch(mode="within", amount=amount, percent=percent, days=3)
    span = criteria.amount_range(option, expected)
    assert span is not None
    assert (span[0] <= bank <= span[1]) == criteria.amount_agrees(option, expected, bank)


def test_the_range_of_the_other_options() -> None:
    amount = Decimal("-86.00")
    assert criteria.amount_range(_option("exact"), amount) == (amount, amount)
    assert criteria.amount_range(_option("any"), amount) is None
    assert criteria.amount_range(_option("within", percent="25"), amount) == (
        Decimal("-107.50"),
        Decimal("-64.50"),
    )


def test_each_criterion_answers_on_its_own() -> None:
    wanted = criteria.Criteria(rule=None, payee="City Water", amount=EXACT)

    def check(text: str, amount: str, days: int) -> tuple[bool, bool, bool, bool]:
        found = criteria.check(
            wanted,
            expected_amount=Decimal("-86.00"),
            due=DUE,
            row=criteria.BankRow(None, text, Decimal(amount), DUE + timedelta(days=days)),
        )
        return found.bank_text, found.amount, found.date, found.matches

    assert check("CITY WATER", "-86.00", 3) == (True, True, True, True)
    assert check("CORNER MARKET", "-86.00", -3) == (False, True, True, False)
    assert check("CITY WATER", "-85.00", 0) == (True, False, True, False)
    assert check("CITY WATER", "-86.00", 4) == (True, True, False, False)


def test_with_nothing_to_compare() -> None:
    wanted = criteria.Criteria(rule=None, payee="City Water", amount=EXACT)
    row = criteria.BankRow(None, "CITY WATER", Decimal("-86.00"), DUE)
    found = criteria.check(wanted, expected_amount=None, due=None, row=row)
    assert (found.bank_text, found.amount, found.date) == (True, True, False)


class TestPatternDates:
    def _dates(self, rrule: str, dtstart: date, start: date, end: date) -> list[date]:
        return forecasting.pattern_dates(rrule, dtstart=dtstart, start=start, end=end)

    def test_a_rule_that_starts_later_is_followed_back(self) -> None:
        found = self._dates(
            "FREQ=MONTHLY;BYMONTHDAY=15", date(2031, 4, 1), date(2031, 1, 1), date(2031, 4, 20)
        )
        assert found == [date(2031, month, 15) for month in (1, 2, 3, 4)]

    def test_the_step_and_the_weekday_are_kept(self) -> None:
        start = date(2031, 4, 4)
        found = self._dates("FREQ=WEEKLY;INTERVAL=2", start, date(2031, 2, 20), start)
        assert found == [start - timedelta(weeks=w) for w in (6, 4, 2, 0)]

    def test_a_day_some_months_lack(self) -> None:
        found = self._dates("FREQ=MONTHLY", date(2031, 5, 31), date(2030, 12, 1), date(2031, 5, 31))
        assert found == [
            date(2030, 12, 31),
            date(2031, 1, 31),
            date(2031, 3, 31),
            date(2031, 5, 31),
        ]
        leap = self._dates("FREQ=YEARLY", date(2032, 2, 29), date(2027, 1, 1), date(2032, 3, 1))
        assert leap == [date(2028, 2, 29), date(2032, 2, 29)]

    def test_an_end_or_a_count_belongs_to_the_schedule_not_the_pattern(self) -> None:
        for rule in ("FREQ=MONTHLY;COUNT=2", "FREQ=MONTHLY;UNTIL=20310510"):
            found = self._dates(rule, date(2031, 4, 10), date(2031, 2, 1), date(2031, 8, 1))
            assert found == [date(2031, month, 10) for month in (2, 3, 4, 5)]

    def test_a_one_time_rule_has_one_day(self) -> None:
        on = date(2031, 4, 10)
        assert self._dates("FREQ=DAILY;COUNT=1", on, date(2031, 1, 1), date(2031, 6, 1)) == [on]

    @given(
        freq=st.sampled_from(["DAILY", "WEEKLY", "MONTHLY", "YEARLY"]),
        interval=st.integers(min_value=1, max_value=7),
        anchor=st.dates(min_value=date(2028, 1, 1), max_value=date(2034, 12, 31)),
        back=st.integers(min_value=0, max_value=200),
    )
    def test_from_the_start_on_it_is_the_rule_itself(
        self, freq: str, interval: int, anchor: date, back: int
    ) -> None:
        rule = f"FREQ={freq};INTERVAL={interval}"
        start, end = anchor - timedelta(days=back), anchor + timedelta(days=200)
        found = self._dates(rule, anchor, start, end)
        assert found == sorted(set(found))
        own = forecasting.expand_rrule(rule, dtstart=anchor, start=start, end=end)
        assert [day for day in found if day >= anchor] == own
