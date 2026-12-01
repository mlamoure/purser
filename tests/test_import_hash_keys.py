"""No collection in the import path is keyed by a number a file chose (#1006).

Python hashes a number by its value modulo the prime 2**61 - 1, the same in
every process, so every multiple of 2305843009213693951 (and of
2.305843009213693951) hashes to 0. A dict or set keyed by a file's amounts,
or by tuples holding them, put such amounts on one probe chain: n lines cost
n**2 comparisons, from a ``read`` token's preview. The keys are now the
amounts spelled as text (``core.numkey.number_key``, a randomized hash), and
the Quicken reader keeps a primary key past 64 bits as text.

The sites, each timed on colliding amounts against the same shape with
ordinary amounts (``tests.bounds``, #1018), a ratio the replaced code broke
tens of times over:

- ``qif_import._balance_only_pairs``: the groups by amount and the set of
  balance-only lines (the review's re-test of #1011: 32,000 lines, 36 s);
- ``qif_import._pair_across_days``: the buckets and queues of #967;
- ``quicken_investments._pair_with_register``: its queues (and the cash
  rows' identity counter);
- ``core.quicken_mac``: the account, payee, category and row indexes, whose
  keys ``int()`` made from any text a file stores.

``number_key`` itself is checked to group exactly as the ``Decimal`` did, so
every output is unchanged (the oracle tests in test_import_balance_pairs.py
and test_import_pairing.py run on the keyed code).

Pure: no database. Everything is synthetic.
"""

import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from purser import qif_import, quicken_investments
from purser.core import import_overrides as co
from purser.core import qif as core_qif
from purser.core import quicken_mac
from purser.core.numkey import number_key
from tests import bounds
from tests.quicken_store import QuickenStore
from tests.test_import_pairing import _pending, _test_keys

BASE = date(2025, 3, 1)
M = 2**61 - 1  # every multiple of it hashes to 0
SMALL = Decimal("2.305843009213693951")  # and every multiple of this


class TestNumberKey:
    def test_equal_values_are_one_key(self) -> None:
        for same in (
            ("5", "5.0", "5.00", "5E0", "0.5E1"),
            ("0", "-0", "0.000", "0E+5", "-0.00"),
            ("1E+3", "1000", "1000.000", "1.000E3"),
            ("-12.340", "-12.34", "-1234E-2"),
        ):
            assert len({number_key(Decimal(text)) for text in same}) == 1, same

    def test_different_values_are_different_keys(self) -> None:
        forty = "1234567890123456789012345678901234567890"
        values = [Decimal(forty), Decimal(forty[:-1] + "1"), Decimal(f"0.{forty}")]
        values += [Decimal(M * k) for k in range(1, 50)] + [SMALL * k for k in range(1, 50)]
        values += [Decimal("5"), Decimal("-5"), Decimal("0.5"), Decimal("50")]
        assert len({number_key(v) for v in values}) == len(values)
        # The hashes collide; the keys do not.
        assert {hash(Decimal(M * k)) for k in range(1, 50)} == {0}

    def test_no_rounding_past_the_context(self) -> None:
        with localcontext() as context:
            context.prec = 5
            assert number_key(Decimal("1.234567")) != number_key(Decimal("1.234568"))

    @settings(max_examples=2_000, deadline=None)
    @given(
        a=st.decimals(allow_nan=False, allow_infinity=False),
        b=st.decimals(allow_nan=False, allow_infinity=False),
        zeros=st.integers(min_value=0, max_value=6),
    )
    def test_one_key_exactly_when_equal(self, a: Decimal, b: Decimal, zeros: int) -> None:
        assert (number_key(a) == number_key(b)) == (a == b)
        # The same value spelled with more trailing zeros is the same key.
        sign, digits, exponent = a.as_tuple()
        assert isinstance(exponent, int)
        longer = Decimal((sign, (*digits, *(0,) * zeros), exponent - zeros))
        assert longer == a and number_key(longer) == number_key(a)


# ---------------------------------------------------------------------------
# The sites, on colliding amounts
# ---------------------------------------------------------------------------


def _report(amounts: list[Decimal]) -> Any:
    """Every line balance-only, on one day, alternating between two accounts,
    each with its own amount: the review's request."""
    with _test_keys():
        template = qif_import._collect(
            core_qif.parse("!Account\nNA\nTBank\n^\n!Type:Bank\nD3/1/2025\nT-5.00\nPP\n^\n"), {}
        ).row_items[0]
    items = [
        replace(
            template,
            qif_name="AB"[n % 2],
            amount=amount,
            date=BASE,
            qif_category="Adjustment",
            content_hash=f"line{n}",
        )
        for n, amount in enumerate(amounts)
    ]
    actions: list[qif_import._Action] = [
        qif_import._FlatCreate(
            qif_name=i.qif_name,
            amount=i.amount,
            date=i.date,
            payee=None,
            description="",
            qif_category=i.qif_category,
            content_hash=i.content_hash,
            status=qif_import.core.Status.POSTED,
        )
        for i in items
    ]
    collected = qif_import._Collected(
        account_names=["A", "B"], row_items=items, groups=[], all_hashes=set()
    )
    names = frozenset({"Adjustment"})
    category_map = qif_import.balance_map({}, names)
    return lambda: qif_import._balance_only_report(collected, actions, {}, category_map, names)


class TestCollidingAmounts:
    """Each site on colliding amounts, timed against the same shape with
    ordinary amounts of the same size and count (``tests.bounds``, #1018):
    about as long now; tens of times longer in the replaced code. No
    absolute budget, so a busy host fails nothing."""

    def test_the_balance_only_pairs(self) -> None:
        n = 16_000
        signs = [1 if i % 2 == 0 else -1 for i in range(n)]
        control = _report([Decimal(i + 1) * signs[i] for i in range(n)])
        for spelling, amounts in (
            ("multiples of 2**61 - 1", [Decimal(M * (i + 1)) * signs[i] for i in range(n)]),
            ("multiples of 2.305843009213693951", [SMALL * (i + 1) * signs[i] for i in range(n)]),
        ):
            attack = _report(amounts)
            assert len(attack()["balance_only"]) == 2
            # Measured: about 1x (the replaced code: about 40x).
            bounds.assert_like_control(
                attack, control, what=f"16,000 balance-only lines, {spelling}"
            )

    def test_the_cross_day_pairing(self) -> None:
        """Legs that two ``[Account]`` entries pair across eight days, each
        pair its own amount."""
        n = 16_000
        matcher = co.Matcher(
            [
                co.Override(
                    index=i,
                    mode="equals",
                    text="ap",
                    category=f"[{other}]",
                    within_days=co.MAX_WITHIN_DAYS,
                )
                for i, other in enumerate(("B", "A"))
            ]
        )

        def legs(amount: Callable[[int], Decimal]) -> list[Any]:
            specs = [("A", "B", -amount(i), 0, 0, 1, 1) for i in range(n)]
            specs += [("B", "A", amount(i), 8, 1, 1, 1) for i in range(n)]
            with _test_keys():
                return _pending(specs)

        def pairing(amount: Callable[[int], Decimal]) -> Callable[[], int]:
            fresh = [legs(amount) for _ in range(2)]  # pairing changes its legs

            def run() -> int:
                pending = fresh.pop() if fresh else legs(amount)
                with _test_keys():
                    qif_import._pair_across_days(pending, {}, frozenset(), matcher)
                return sum(1 for entry in pending if entry.leg.booked != entry.leg.date)

            return run

        assert pairing(lambda i: Decimal(M * (i + 1)))() == n
        # Measured: about 1x (the replaced code: about 70x).
        bounds.assert_like_control(
            pairing(lambda i: Decimal(M * (i + 1))),
            pairing(lambda i: Decimal(i + 1)),
            what="16,000 colliding legs a side",
            runs=2,
        )

    def test_the_investment_pairing(self) -> None:
        n = 32_000

        class Line:
            def __init__(self, on: date, amount: Decimal) -> None:
                self.on, self.amount = on, amount

        entry = co.Override(index=0, mode="equals", text="ap", category="[A]", within_days=14)
        decided: dict[int, co.Override | None] = dict.fromkeys(range(n), entry)

        def pairing(amounts: list[Decimal]) -> Callable[[], dict[int, int]]:
            lines = [Line(BASE, amount) for amount in amounts]
            legs = [("A", BASE + timedelta(days=1), amount, 14) for amount in amounts]
            return lambda: quicken_investments._pair_with_register(lines, decided, legs)

        attack = pairing([Decimal(M * (i + 1)) for i in range(n)])
        assert len(attack()) == n
        # Measured: about 1x (the replaced code: about 100x).
        bounds.assert_like_control(
            attack,
            pairing([Decimal(i + 1) for i in range(n)]),
            what="32,000 colliding investment rows",
        )

    def test_the_quicken_readers_primary_keys(self, tmp_path: Path) -> None:
        """A file may store any text in a Z_PK column; ``int()`` made each a
        key, and huge integers that share a hash a quadratic index. The
        control stores small numbers as text."""
        n = 200_000

        def file(name: str, key: Callable[[int], str]) -> Path:
            path = tmp_path / name
            store = QuickenStore(path)
            store.add_account("Example Checking")
            store.close()
            with sqlite3.connect(path) as connection:
                connection.executescript(
                    "DROP TABLE ZUSERPAYEE; CREATE TABLE ZUSERPAYEE "
                    "(Z_PK, Z_ENT INTEGER, ZNAME VARCHAR, ZINTERNALNAME VARCHAR);"
                )
                connection.executemany(
                    "INSERT INTO ZUSERPAYEE VALUES (?, 40, ?, NULL)",
                    [(key(i), f"Example Payee {i}") for i in range(n)],
                )
            return path

        attack = file("colliding.quicken", lambda i: str(M * (i + 1)))
        control = file("ordinary.quicken", lambda i: str(i + 1))
        assert [a.name for a in quicken_mac.read(attack).accounts] == ["Example Checking"]
        # Measured: about 1x (the replaced code: about 30x).
        bounds.assert_like_control(
            lambda: quicken_mac.read(attack),
            lambda: quicken_mac.read(control),
            what="200,000 colliding payee keys",
        )

    def test_a_primary_key_in_range_is_still_the_int(self) -> None:
        assert quicken_mac._pk(5) == 5
        assert quicken_mac._pk("5") == 5
        assert quicken_mac._pk(2**63 - 1) == 2**63 - 1
        assert quicken_mac._pk(-(2**63)) == -(2**63)
        assert quicken_mac._pk(2**63) == f"pk:{2**63}"
        assert quicken_mac._pk(str(M * 7)) == f"pk:{M * 7}"
