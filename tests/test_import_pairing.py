"""Cross-day transfer pairing in the import planner stays linear (issue #960).

``qif_import._pair_across_days`` (the register half, #893) and
``quicken_investments._pair_with_register`` (the investment half, #894) once
listed every candidate pair before choosing any: N legs on each side of one
amount made N² of them, and the QIF and CSV previews, which run the first,
need only ``read``. They now find the same pairs per (account, amount, date)
queue. The override matcher both run beside them remembered every entry's
position for every distinct payee; it now remembers a bounded number of
payees.

The implementations they replaced are kept here as the oracles: the property
tests run both on random inputs (ties, duplicates, zero amounts, both signs,
windows of 0, 1 and many days) and require identical results. The bound
tests hold the pathological shape to a time and a peak-memory budget
(``tracemalloc``); they fail against the replaced code.

Pure: no database. The content-hash key is a fixed test key for the duration
of each test.
"""

import copy
import time
import tracemalloc
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from purser import crypto, qif_import, quicken_investments
from purser.core import import_overrides as co
from purser.core import qif as core_qif
from purser.qif_import import (
    QifAccountOptions,
    _is_older,
    _Leg,
    _options_for,
    _PendingLeg,
    _transfer_hash,
)
from tests import bounds

BASE = date(2025, 3, 1)


@contextmanager
def _test_keys() -> Iterator[None]:
    """A fixed content-hash key, so hashing needs no database."""
    purposes = (crypto.CONTENT_HASH_PURPOSE, crypto.BLIND_INDEX_PURPOSE)
    before = {p: crypto._dek_cache.get(p) for p in purposes}
    for p in purposes:
        crypto._dek_cache[p] = (p.encode() * 32)[:32]
    try:
        yield
    finally:
        for p, key in before.items():
            if key is None:
                crypto._dek_cache.pop(p, None)
            else:
                crypto._dek_cache[p] = key


# ---------------------------------------------------------------------------
# The oracles: the implementations as merged with #902 (f0ef622e), verbatim
# but for the names they import.
# ---------------------------------------------------------------------------


def _oracle_pair_across_days(
    pending: list[_PendingLeg],
    options: dict[str, QifAccountOptions],
    skip: frozenset[str],
    matcher: co.Matcher,
) -> None:
    by_identity: dict[str, dict[str, list[tuple[int, _PendingLeg]]]] = {}
    for position, entry in enumerate(pending):
        sides = by_identity.setdefault(entry.first_transfer, {})
        sides.setdefault(entry.leg.qif_name, []).append((position, entry))
    loose: list[tuple[int, _PendingLeg]] = []
    for sides in by_identity.values():
        ordered = [sorted(side, key=lambda p: p[1].pair_key) for side in sides.values()]
        paired = min(len(side) for side in ordered) if len(ordered) == 2 else 0
        for side in ordered:
            loose.extend(side[paired:])

    def window(entry: _PendingLeg) -> int | None:
        if entry.leg.override is None:
            return None
        return matcher.overrides[entry.leg.override].window

    sent = {(e.leg.qif_name, e.leg.other_name) for _, e in loose if e.leg.override is not None}
    buckets: dict[tuple[str, str, Decimal], list[tuple[int, _PendingLeg]]] = {}
    for position, entry in sorted(loose, key=lambda p: p[0]):
        leg = entry.leg
        if entry.peer or leg.other_name in skip or leg.qif_name == leg.other_name:
            continue
        if leg.override is None and (leg.other_name, leg.qif_name) not in sent:
            continue
        low, high = sorted((leg.qif_name, leg.other_name))
        buckets.setdefault((low, high, abs(leg.amount)), []).append((position, entry))

    reach = timedelta(days=co.MAX_WITHIN_DAYS)
    edges: list[tuple[int, int, int, _PendingLeg, _PendingLeg]] = []
    for (low, _high, _amount), legs in buckets.items():
        lows = [p for p in legs if p[1].leg.qif_name == low]
        highs = sorted((p for p in legs if p[1].leg.qif_name != low), key=lambda p: p[1].leg.date)
        high_dates = [p[1].leg.date for p in highs]
        for x_pos, x in lows:
            start = bisect_left(high_dates, x.leg.date - reach)
            end = bisect_right(high_dates, x.leg.date + reach)
            for y_pos, y in highs[start:end]:
                if x.leg.amount != -y.leg.amount:
                    continue
                limits = [w for w in (window(x), window(y)) if w is not None]
                if not limits:
                    continue
                gap = abs((x.leg.date - y.leg.date).days)
                if 0 < gap <= min(limits):
                    first, second = sorted((x_pos, y_pos))
                    edges.append((gap, first, second, x, y))
    edges.sort(key=lambda e: (e[0], e[1], e[2]))
    taken: set[int] = set()
    for _gap, _first, _second, x, y in edges:
        if id(x) in taken or id(y) in taken:
            continue
        taken.update((id(x), id(y)))
        booked = min(x.leg.date, y.leg.date)
        for entry, mate in ((x, y), (y, x)):
            leg = entry.leg
            leg.booked = booked
            entry.date_iso = booked.isoformat()
            entry.first_transfer = _transfer_hash(
                leg.qif_name, leg.other_name, entry.date_iso, leg.amount
            )
            entry.pair_key = (
                (leg.date, mate.leg.date)
                if leg.qif_name <= leg.other_name
                else (mate.leg.date, leg.date)
            )
            leg.other_older = _is_older(mate.leg.date, _options_for(options, leg.other_name).cutoff)


def _oracle_pair_with_register(
    lines: Sequence[Any],
    decided: dict[int, co.Override | None],
    legs: Sequence[tuple[str, date, Decimal, int]],
) -> dict[int, int]:
    edges: list[tuple[int, int, int]] = []
    for position, override in decided.items():
        target = qif_import.account_target(override.category) if override is not None else None
        if override is None or target is None:
            continue
        line = lines[position]
        for leg_at, (peer, when, amount, window) in enumerate(legs):
            gap = abs((line.on - when).days)
            if peer == target and amount == line.amount and gap <= min(override.window, window):
                edges.append((gap, position, leg_at))
    edges.sort()
    rows: dict[int, int] = {}
    used: set[int] = set()
    for gap, position, leg_at in edges:
        if position in rows or leg_at in used:
            continue
        rows[position] = gap
        used.add(leg_at)
    return rows


# ---------------------------------------------------------------------------
# Equivalence
# ---------------------------------------------------------------------------

ACCOUNTS = ("A", "B", "C")
AMOUNTS = (
    Decimal("5"),
    Decimal("-5"),
    Decimal("5.00"),
    Decimal("-5.00"),
    Decimal("0"),
    Decimal("-7.25"),
    Decimal("7.25"),
)
# None: the entry gives no within_days (the default window). 20 is past the
# widest window the request validation takes; both implementations stop at 14.
WINDOWS = (None, 0, 1, 2, 3, 13, 14, 20)


def _pools(dense: bool) -> tuple[tuple[str, ...], tuple[Decimal, ...], int]:
    """Accounts, amounts and the last day to draw from. Dense pools put many
    legs on one queue and many candidates at one distance, so a wrong
    tie-break or a wrong queue shows."""
    if dense:
        return ("A", "B"), (Decimal("5"), Decimal("-5"), Decimal("5.00"), Decimal("0")), 4
    return ACCOUNTS, AMOUNTS, 20


def _leg_specs(dense: bool) -> st.SearchStrategy[tuple[Any, ...]]:
    accounts, amounts, last = _pools(dense)
    return st.tuples(
        st.sampled_from(accounts),  # file account
        st.sampled_from((*accounts, "C")),  # the account the leg names
        st.sampled_from(amounts),
        st.integers(min_value=0, max_value=last),  # day
        st.one_of(st.none(), st.integers(min_value=0, max_value=3)),  # override position
        st.integers(min_value=0, max_value=3),  # mirror (the file links the other side) when 0
        st.integers(min_value=0, max_value=9),  # peer (a file-named counterpart) when 0
    )


def _pending(specs: list[tuple[Any, ...]]) -> list[_PendingLeg]:
    """Legs the way ``_collect`` makes them: the symmetric transfer identity
    on the leg's own date, and the date pair the same on both sides."""
    out: list[_PendingLeg] = []

    def leg(qif: str, other: str, amount: Decimal, day: date, override: int | None) -> None:
        out.append(
            _PendingLeg(
                leg=_Leg(
                    qif_name=qif,
                    other_name=other,
                    amount=amount,
                    date=day,
                    booked=day,
                    description="synthetic",
                    has_description=True,
                    flat_hash=f"flat-{len(out)}",
                    self_older=True,
                    other_older=True,
                    cleared=False,
                    cleared_mark=False,
                    override=override,
                ),
                first_transfer=_transfer_hash(qif, other, day.isoformat(), amount),
                date_iso=day.isoformat(),
                pair_key=(day, day),
                peer=False,
            )
        )

    for qif, other, amount, offset, override, mirror, peer in specs:
        day = BASE + timedelta(days=offset)
        leg(qif, other, amount, day, override)
        out[-1].peer = peer == 0
        if mirror == 0:
            leg(other, qif, -amount, day, None)
    return out


def _state(pending: list[_PendingLeg]) -> list[tuple[Any, ...]]:
    return [
        (e.leg.booked, e.date_iso, e.first_transfer, e.pair_key, e.leg.other_older, e.peer)
        for e in pending
    ]


class TestSameChoiceAsBefore:
    @settings(max_examples=600, deadline=None)
    @given(
        specs=st.booleans().flatmap(lambda dense: st.lists(_leg_specs(dense), max_size=50)),
        windows=st.lists(st.sampled_from(WINDOWS), min_size=4, max_size=4),
        cutoffs=st.dictionaries(
            st.sampled_from(ACCOUNTS), st.integers(min_value=0, max_value=20), max_size=3
        ),
        skip_c=st.booleans(),
    )
    def test_pair_across_days_matches_the_oracle(
        self,
        specs: list[tuple[Any, ...]],
        windows: list[int | None],
        cutoffs: dict[str, int],
        skip_c: bool,
    ) -> None:
        matcher = co.Matcher(
            [
                co.Override(index=i, mode="contains", text="x", category="[A]", within_days=window)
                for i, window in enumerate(windows)
            ]
        )
        options = {
            name: QifAccountOptions(cutoff=BASE + timedelta(days=day))
            for name, day in cutoffs.items()
        }
        skip = frozenset({"C"}) if skip_c else frozenset()
        with _test_keys():
            pending = _pending(specs)
            expected, actual = copy.deepcopy(pending), copy.deepcopy(pending)
            _oracle_pair_across_days(expected, options, skip, matcher)
            qif_import._pair_across_days(actual, options, skip, matcher)
        assert _state(actual) == _state(expected)
        assert actual == expected

    @settings(max_examples=40, deadline=None)
    @given(
        n_a=st.integers(min_value=0, max_value=60),
        n_b=st.integers(min_value=0, max_value=60),
        days=st.integers(min_value=1, max_value=16),
        window=st.sampled_from(WINDOWS),
    )
    def test_dense_ties_match_the_oracle(
        self, n_a: int, n_b: int, days: int, window: int | None
    ) -> None:
        """Many identical legs on few days: every choice is a tie on the
        distance, settled by file order."""
        specs = [("A", "B", Decimal("-5"), i % days, 0, 1, 1) for i in range(n_a)]
        specs += [("B", "A", Decimal("5"), (i * 7) % days, 1, 1, 1) for i in range(n_b)]
        matcher = co.Matcher(
            [
                co.Override(index=i, mode="contains", text="x", category=c, within_days=window)
                for i, c in enumerate(("[B]", "[A]"))
            ]
        )
        with _test_keys():
            pending = _pending(specs)
            expected, actual = copy.deepcopy(pending), copy.deepcopy(pending)
            _oracle_pair_across_days(expected, {}, frozenset(), matcher)
            qif_import._pair_across_days(actual, {}, frozenset(), matcher)
        assert actual == expected

    def test_equal_distances_either_side_take_the_earlier_leg_across_days(self) -> None:
        """An A leg with B legs a day after and a day before, in that file
        order: the first of them pairs."""
        specs = [
            ("A", "B", Decimal("-5"), 5, 0, 1, 1),
            ("B", "A", Decimal("5"), 6, 1, 1, 1),
            ("B", "A", Decimal("5"), 4, 1, 1, 1),
        ]
        matcher = co.Matcher(
            [
                co.Override(index=i, mode="contains", text="x", category=c)
                for i, c in enumerate(("[B]", "[A]"))
            ]
        )
        with _test_keys():
            pending = _pending(specs)
            expected, actual = copy.deepcopy(pending), copy.deepcopy(pending)
            _oracle_pair_across_days(expected, {}, frozenset(), matcher)
            qif_import._pair_across_days(actual, {}, frozenset(), matcher)
        assert [e.leg.booked for e in expected] == [
            BASE + timedelta(days=5),
            BASE + timedelta(days=5),
            BASE + timedelta(days=4),
        ]
        assert actual == expected

    @settings(max_examples=600, deadline=None)
    @given(
        dense=st.booleans(),
        asked=st.data(),
    )
    def test_pair_with_register_matches_the_oracle(self, dense: bool, asked: st.DataObject) -> None:
        accounts, amounts, last = _pools(dense)
        rows: list[tuple[int, Decimal, tuple[str, int | None] | None]] = asked.draw(
            st.lists(
                st.tuples(
                    st.integers(min_value=0, max_value=last),
                    st.sampled_from(amounts),
                    st.one_of(
                        st.none(),
                        st.tuples(
                            st.sampled_from(("[A]", "[B]", "Food", "[ ]")),
                            st.sampled_from(WINDOWS),
                        ),
                    ),
                ),
                max_size=50,
            )
        )
        legs: list[tuple[str, int, Decimal, int]] = asked.draw(
            st.lists(
                st.tuples(
                    st.sampled_from((*accounts, "C")),
                    st.integers(min_value=0, max_value=last),
                    st.sampled_from(amounts),
                    st.sampled_from((0, 1, 2, 3, 13, 14)),
                ),
                max_size=50,
            )
        )
        lines = [_Line(BASE + timedelta(days=day), amount) for day, amount, _ in rows]
        decided: dict[int, co.Override | None] = {}
        for position, (_day, _amount, target) in enumerate(rows):
            if not asked.draw(st.booleans()):
                continue  # not asked: no override decision at all
            decided[position] = (
                None
                if target is None
                else co.Override(
                    index=position,
                    mode="contains",
                    text="x",
                    category=target[0],
                    within_days=target[1],
                )
            )
        register = [(peer, BASE + timedelta(days=day), amount, w) for peer, day, amount, w in legs]
        expected = _oracle_pair_with_register(lines, decided, register)
        actual = quicken_investments._pair_with_register(lines, decided, register)
        assert actual == expected
        assert list(actual.items()) == list(expected.items())

    def test_equal_distances_either_side_take_the_earlier_leg(self) -> None:
        """A row with a leg a day after and a leg a day before, in that list
        order, takes the first: the day-before leg is left for the next row,
        which has nothing else within reach."""
        entry = co.Override(index=0, mode="equals", text="ap", category="[A]", within_days=2)
        lines = [
            _Line(BASE + timedelta(days=5), Decimal("5.00")),
            _Line(BASE + timedelta(days=3), Decimal("5.00")),
        ]
        legs = [
            ("A", BASE + timedelta(days=6), Decimal("5.00"), 2),
            ("A", BASE + timedelta(days=4), Decimal("5.00"), 2),
        ]
        decided: dict[int, co.Override | None] = {0: entry, 1: entry}
        expected = _oracle_pair_with_register(lines, decided, legs)
        assert expected == {0: 1, 1: 1}
        assert quicken_investments._pair_with_register(lines, decided, legs) == expected


@dataclass(frozen=True)
class _Line:
    on: date
    amount: Decimal


# ---------------------------------------------------------------------------
# Bounds: the shape that was quadratic
# ---------------------------------------------------------------------------


def _measured(call: Any) -> tuple[Any, float, float]:
    """``call()``'s result, seconds and peak traced MiB."""
    tracemalloc.start()
    try:
        started = time.perf_counter()
        result = call()
        elapsed = time.perf_counter() - started
        peak = tracemalloc.get_traced_memory()[1] / 2**20
    finally:
        tracemalloc.stop()
    return result, elapsed, peak


def _qif(rows_per_side: int, *, own_amounts: bool = False) -> str:
    """N identical unlinked rows in A and N in B a day later, which two
    ``[Account]`` entries send to each other: the review's request (#960).
    With ``own_amounts`` each pair has its own amount: the control, which
    every version pairs in linear time."""

    def amount(i: int) -> str:
        return f"{5 + i}.00" if own_amounts else "5.00"

    out = ["!Account\nNA\nTBank\n^\n!Type:Bank\n"]
    out += [f"D3/1'25\nT-{amount(i)}\nPAP\nLBills\n^\n" for i in range(rows_per_side)]
    out += ["!Account\nNB\nTBank\n^\n!Type:Bank\n"]
    out += [f"D3/2'25\nT{amount(i)}\nPAP\nLPay\n^\n" for i in range(rows_per_side)]
    return "".join(out)


def _collect_paired(rows_per_side: int, *, own_amounts: bool = False) -> int:
    matcher = co.Matcher(
        [
            co.Override(
                index=i,
                mode="equals",
                text="ap",
                category=f"[{other}]",
                file_account=account,
                within_days=co.MAX_WITHIN_DAYS,
            )
            for i, (account, other) in enumerate((("A", "B"), ("B", "A")))
        ]
    )
    parsed = core_qif.parse(_qif(rows_per_side, own_amounts=own_amounts))
    collected = qif_import._collect(parsed, {}, matcher=matcher)
    return sum(1 for group in collected.groups if len(group.legs) == 2)


class TestBounded:
    """Memory budgets (``tracemalloc`` peaks, which load does not move) and,
    for time, each shape against a control of the same size that every
    version handles in linear time (``tests.bounds``, #1018): no absolute
    seconds. The small size runs first: on the replaced code it already
    breaks the memory budget (about 170 MiB of candidate pairs), so the
    large one, which would need tens of GiB there, is never reached."""

    def test_the_register_pairing_is_linear(self) -> None:
        with _test_keys():
            paired, _, peak = _measured(lambda: _collect_paired(1_000))
            assert paired == 1_000
            # Measured: about 3 MiB.
            assert peak < 32, f"{peak:.0f} MiB for 1,000 rows a side"
            # 10,000 rows a side (a QIF of about 400 KB). Measured: 31 MiB.
            paired, _, peak = _measured(lambda: _collect_paired(10_000))
            assert paired == 10_000
            assert peak < 256, f"{peak:.0f} MiB for 10,000 rows a side"
            # Measured: about 1x (the replaced code: about 30x).
            bounds.assert_like_control(
                lambda: _collect_paired(4_000),
                lambda: _collect_paired(4_000, own_amounts=True),
                what="4,000 identical rows a side",
            )

    def test_the_investment_pairing_is_linear(self) -> None:
        def pair(n: int, *, legs: int | None = None) -> dict[int, int]:
            day = BASE
            lines = [_Line(day, Decimal("5.00"))] * n
            entry = co.Override(index=0, mode="equals", text="ap", category="[A]", within_days=14)
            decided: dict[int, co.Override | None] = dict.fromkeys(range(n), entry)
            register = [("A", day + timedelta(days=1), Decimal("5.00"), 14)] * (legs or n)
            return quicken_investments._pair_with_register(lines, decided, register)

        # Measured: 0.2 MiB, then 17 MiB.
        paired, _, peak = _measured(lambda: pair(1_000))
        assert len(paired) == 1_000
        assert peak < 32, f"{peak:.0f} MiB for 1,000 rows"
        paired, _, peak = _measured(lambda: pair(50_000))
        assert len(paired) == 50_000
        assert peak < 256, f"{peak:.0f} MiB for 50,000 rows"
        # The control asks the same rows against one leg: the replaced code
        # compared every row with every leg, whatever their amounts, so only
        # a short register is linear in every version. Measured: about 0.2x
        # (the replaced code: hundreds of times).
        bounds.assert_like_control(
            lambda: pair(20_000),
            lambda: pair(20_000, legs=1),
            what="20,000 identical investment rows against 20,000 legs",
        )

    def test_the_override_matcher_remembers_a_bounded_number_of_payees(self) -> None:
        """Many entries filed under one token and many distinct payees: the
        matcher remembered every entry's position for every payee, so the
        request's two sizes multiplied in memory (4,000 payees and 1,000
        entries held about 32 MiB of positions; at the body limit, many
        GiB)."""
        entries = [
            co.Override(
                index=i, mode="contains", text="ap", category="food", amount_min=Decimal("1000")
            )
            for i in range(1_000)
        ]
        matcher = co.Matcher(entries)

        def decide_all() -> None:
            for i in range(4_000):
                decided = matcher.decide(
                    file_account="A",
                    payee=f"ap {i}",
                    amount=Decimal("-5.00"),
                    date=BASE,
                    file_category="x",
                )
                assert decided is None

        _, _, peak = _measured(decide_all)
        # Measured: about 8 MiB (at most TEXT_HITS_KEPT payees' positions).
        # Memory is the bound here; load does not move it (#1018).
        assert peak < 20, f"{peak:.0f} MiB for 4,000 payees under 1,000 entries"
        assert len(matcher._text_hits) <= co.TEXT_HITS_KEPT


# ---------------------------------------------------------------------------
# #837: linked legs dated apart pair after the entries' pairs, never instead
# ---------------------------------------------------------------------------


def _loose(pending: list[_PendingLeg]) -> list[tuple[int, _PendingLeg]]:
    """(position, leg) of the legs no leg of the other account partners
    under the same identity, as both passes count them."""
    by_identity: dict[str, dict[str, list[tuple[int, _PendingLeg]]]] = {}
    for position, entry in enumerate(pending):
        sides = by_identity.setdefault(entry.first_transfer, {})
        sides.setdefault(entry.leg.qif_name, []).append((position, entry))
    loose: list[tuple[int, _PendingLeg]] = []
    for sides in by_identity.values():
        ordered = [sorted(side, key=lambda p: p[1].pair_key) for side in sides.values()]
        paired = min(len(side) for side in ordered) if len(ordered) == 2 else 0
        for side in ordered:
            loose.extend(side[paired:])
    return loose


def _oracle_pair_linked(
    pending: list[_PendingLeg], options: dict[str, QifAccountOptions], skip: frozenset[str]
) -> None:
    """Every candidate pair of two linked legs still without a partner,
    sorted by (days apart, earlier position, later position), taken
    greedily: what ``_pair_linked_across_days`` finds without listing them."""
    loose = _loose(pending)
    linked = [
        (p, e)
        for p, e in loose
        if e.leg.override is None
        and not e.peer
        and e.leg.other_name not in skip
        and e.leg.qif_name != e.leg.other_name
    ]
    edges = []
    for i, (x_pos, x) in enumerate(linked):
        for y_pos, y in linked[i + 1 :]:
            if (x.leg.qif_name, x.leg.other_name) != (y.leg.other_name, y.leg.qif_name):
                continue
            if x.leg.amount != -y.leg.amount:
                continue
            gap = abs((x.leg.date - y.leg.date).days)
            if 0 < gap <= co.DEFAULT_WITHIN_DAYS:
                first, second = sorted((x_pos, y_pos))
                edges.append((gap, first, second, x, y))
    edges.sort(key=lambda e: (e[0], e[1], e[2]))
    taken: set[int] = set()
    for _gap, _first, _second, x, y in edges:
        if id(x) in taken or id(y) in taken:
            continue
        taken.update((id(x), id(y)))
        booked = min(x.leg.date, y.leg.date)
        for entry, mate in ((x, y), (y, x)):
            leg = entry.leg
            leg.booked = booked
            entry.date_iso = booked.isoformat()
            entry.first_transfer = _transfer_hash(
                leg.qif_name, leg.other_name, entry.date_iso, leg.amount
            )
            entry.pair_key = (
                (leg.date, mate.leg.date)
                if leg.qif_name <= leg.other_name
                else (mate.leg.date, leg.date)
            )
            leg.other_older = _is_older(mate.leg.date, _options_for(options, leg.other_name).cutoff)


class TestLinkedLegsAcrossDays:
    @settings(max_examples=300, deadline=None)
    @given(
        specs=st.booleans().flatmap(lambda dense: st.lists(_leg_specs(dense), max_size=50)),
        cutoffs=st.dictionaries(
            st.sampled_from(ACCOUNTS), st.integers(min_value=0, max_value=20), max_size=3
        ),
        skip_c=st.booleans(),
    )
    def test_the_linked_pass_matches_its_oracle(
        self, specs: list[tuple[Any, ...]], cutoffs: dict[str, int], skip_c: bool
    ) -> None:
        options = {
            name: QifAccountOptions(cutoff=BASE + timedelta(days=day))
            for name, day in cutoffs.items()
        }
        skip = frozenset({"C"}) if skip_c else frozenset()
        linked = [(*spec[:4], None, *spec[5:]) for spec in specs]
        with _test_keys():
            pending = _pending(linked)
            expected, actual = copy.deepcopy(pending), copy.deepcopy(pending)
            _oracle_pair_linked(expected, options, skip)
            qif_import._pair_linked_across_days(actual, options, skip)
        assert _state(actual) == _state(expected)

    @settings(max_examples=300, deadline=None)
    @given(
        specs=st.booleans().flatmap(lambda dense: st.lists(_leg_specs(dense), max_size=50)),
        windows=st.lists(st.sampled_from(WINDOWS), min_size=4, max_size=4),
    )
    def test_the_linked_pass_never_changes_a_pair_an_entry_made(
        self, specs: list[tuple[Any, ...]], windows: list[int | None]
    ) -> None:
        """Run after the entries' pass (as ``_collect`` runs them), the linked
        pass changes no leg that pass paired, and pairs no entry's leg."""
        matcher = co.Matcher(
            [
                co.Override(index=i, mode="contains", text="x", category="[A]", within_days=window)
                for i, window in enumerate(windows)
            ]
        )
        with _test_keys():
            pending = _pending(specs)
            given_ = _state(pending)
            qif_import._pair_across_days(pending, {}, frozenset(), matcher)
            # The legs the entries' pass paired: the ones it changed.
            paired = [was != now for was, now in zip(given_, _state(pending), strict=True)]
            before = _state(pending)
            qif_import._pair_linked_across_days(pending, {}, frozenset())
            after = _state(pending)
        for entry, was_paired, was, now in zip(pending, paired, before, after, strict=True):
            if entry.leg.override is not None or was_paired:
                assert now == was

    def test_a_leg_the_entries_pass_paired_is_not_paired_again(self) -> None:
        """The review's trace: A's linked row on day 0 pairs in the entries'
        pass with B's entry row a day later. In one text A then holds two
        legs of that identity (its other row on day 0 writes the amount
        differently) and B one, so a recount leaves the paired row loose;
        the linked pass still leaves it with the entry's row."""
        matcher = co.Matcher(
            [co.Override(index=0, mode="contains", text="x", category="[A]", within_days=None)]
        )
        specs = [
            ("A", "B", Decimal("-5"), 0, None, 1, 1),
            ("A", "B", Decimal("-5.00"), 0, None, 1, 1),
            ("B", "A", Decimal("5"), 1, 0, 1, 1),
            ("B", "A", Decimal("5"), 2, None, 1, 1),
        ]
        with _test_keys():
            pending = _pending(specs)
            qif_import._pair_across_days(pending, {}, frozenset(), matcher)
            row, other_text, entry, later = pending
            assert row.pair_key == entry.pair_key == (BASE, BASE + timedelta(days=1))
            qif_import._pair_linked_across_days(pending, {}, frozenset())
        assert row.first_transfer == entry.first_transfer
        assert row.pair_key == (BASE, BASE + timedelta(days=1))
        assert row.leg.booked == BASE
        # B's later row stays on its own date.
        assert later.leg.booked == BASE + timedelta(days=2)
        assert other_text.leg.booked == BASE

    def test_the_linked_pass_is_linear(self) -> None:
        """N identical linked rows each side, a day apart: every pair found,
        in about the time of N rows of distinct amounts."""

        def collect(n: int, *, own_amounts: bool = False) -> int:
            rows_a = "".join(
                f"D3/1/2025\nT-{(i + 1) if own_amounts else 5}.00\nPap\nL[B]\n^\n" for i in range(n)
            )
            rows_b = "".join(
                f"D3/2/2025\nT{(i + 1) if own_amounts else 5}.00\nPap\nL[A]\n^\n" for i in range(n)
            )
            content = (
                f"!Account\nNA\nTBank\n^\n!Type:Bank\n{rows_a}"
                f"!Account\nNB\nTBank\n^\n!Type:Bank\n{rows_b}"
            )
            collected = qif_import._collect(core_qif.parse(content), {})
            return sum(1 for group in collected.groups if len(group.legs) == 2)

        with _test_keys():
            paired, _, peak = _measured(lambda: collect(5_000))
            assert paired == 5_000
            assert peak < 256, f"{peak:.0f} MiB for 5,000 rows a side"
            bounds.assert_like_control(
                lambda: collect(4_000),
                lambda: collect(4_000, own_amounts=True),
                what="4,000 identical linked rows a side",
            )
