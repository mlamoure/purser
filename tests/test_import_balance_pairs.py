"""The import planner's pairing passes stay linear (issue #1006).

``qif_import._balance_only_report`` (#983) listed possible transfers among
balance-only lines by comparing every outgoing line with every incoming line
of the same absolute amount, on every QIF and CSV preview (lines without a
category always took part, so a read token needed no option and nothing of
the ledger), and copied the whole ``category_map`` once per categorized
line. ``transfers._plan_named_merges`` and ``qif_import._unpaired_transfers``
(#985) scanned the named account's whole pool for each one-leg row. They now
look up candidates through ``core.nearest.NearestByDay``.

The implementations they replaced are kept here as the oracles, verbatim
but for their names: the property tests run both on random inputs (ties on
the distance, duplicates, equal lines in both lists, one account or many,
zero amounts, two spellings of one amount, dates years apart) and require
identical results, order included. The bound tests hold the pathological
shapes to a time and a peak-memory budget (``tracemalloc``); they fail
against the replaced code.

Pure: no database.
"""

import time
import tracemalloc
import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from datetime import date as date_type
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from purser import ledger as ledger_service
from purser import matching, qif_import, transfers
from purser.core import import_overrides as core_overrides
from purser.core import matching as core_matching
from purser.core import qif as core_qif
from purser.core.nearest import NearestByDay
from purser.ledger import LedgerError
from purser.models import Posting, Transaction
from purser.qif_import import (
    _BALANCE_LARGEST,
    _BALANCE_PAIR_DAYS,
    _BALANCE_PAIRS,
    _Action,
    _category_lines,
    _Collected,
    _Decisions,
    _FlatCreate,
    _SplitCreate,
    _Tally,
    category_path,
)
from purser.transfers import PlannedMerge
from tests import bounds
from tests.test_import_pairing import _test_keys

BASE = date(2025, 3, 1)
ADJUSTMENTS = ledger_service.BALANCE_ADJUSTMENTS_PATH
Line = tuple[str, date, Decimal, str | None]


# ---------------------------------------------------------------------------
# The oracles: the implementations as merged with #1001 (67d08ecb), verbatim
# but for their names.
# ---------------------------------------------------------------------------


def _oracle_balance_only_report(
    collected: _Collected,
    actions: list[_Action],
    decisions: _Decisions,
    category_map: Mapping[str, str],
    names: frozenset[str],
) -> dict[str, Any]:
    """What this run books to the balance-adjustments category, out of
    spending and income (#983), for the preview and the commit alike.

    A category line goes there when the override that decides it names the
    category (``balance_only``), or, with none deciding it, when its file
    category maps there (``balance_only_categories``, or ``category_map``).

    ``balance_only``: per file account, year and file category, the lines
    and their total this run books (``lines``, ``amount``) and those an
    earlier import already holds, which stay where they were booked
    (``already_imported``). ``balance_only_largest``: the largest such lines
    this run books, by size. ``balance_only_pairs``: two lines this run books
    on two accounts, each balance-only or without a category, of opposite
    amounts dated at most a week apart: often a transfer between the two
    accounts the source never linked, which is worth fixing at the source
    (or with an ``[Account]`` override) rather than leaving as two balance
    adjustments. ``balance_only_unused``: the request's names no line of the
    file carries. No payee is named (§9)."""
    target = ledger_service.BALANCE_ADJUSTMENTS_PATH
    written = {a.content_hash for a in actions if isinstance(a, _FlatCreate | _SplitCreate)}
    booked: dict[tuple[str, int, str | None], _Tally] = {}
    held: dict[tuple[str, int, str | None], _Tally] = {}
    used: set[str] = set()
    lines: list[tuple[str, date_type, Decimal, str | None]] = []
    loose: list[tuple[str, date_type, Decimal, str | None]] = []

    def goes_there(
        override: core_overrides.Override | None, category: str | None, amount: Decimal
    ) -> bool:
        if override is not None:
            return override.category == target
        if category is None:
            return False
        try:
            return category_path(category, amount, dict(category_map)) == target
        except LedgerError:
            return False

    for item in collected.row_items:
        lands = item.content_hash in written
        for position, (file_category, amount) in enumerate(_category_lines(item)):
            if file_category is not None:
                used.add(file_category)
            override = decisions.get((item.content_hash, position))
            if not goes_there(override, file_category, amount):
                if lands and file_category is None and override is None:
                    loose.append((item.qif_name, item.date, amount, None))
                continue
            key = (item.qif_name, item.date.year, file_category)
            if lands:
                booked.setdefault(key, _Tally()).add(amount)
                lines.append((item.qif_name, item.date, amount, file_category))
            elif item.cutoff_ok:
                held.setdefault(key, _Tally()).add(amount)
    for group in collected.groups:
        for leg in group.legs:
            if leg.file_category is not None:
                used.add(leg.file_category)

    def shape(line: tuple[str, date_type, Decimal, str | None]) -> dict[str, Any]:
        name, when, amount, category = line
        return {
            "file_account": name,
            "date": when.isoformat(),
            "amount": str(amount),
            "file_category": category,
        }

    largest = sorted(lines, key=lambda x: (-abs(x[2]), x[1], x[0]))[:_BALANCE_LARGEST]
    # Opposite lines on two accounts within a week: nearest first, each once.
    by_size: dict[Decimal, list[tuple[str, date_type, Decimal, str | None]]] = {}
    for line in [*lines, *loose]:
        by_size.setdefault(abs(line[2]), []).append(line)
    pairs: list[tuple[int, Any, Any]] = []
    for group_lines in by_size.values():
        out = sorted((x for x in group_lines if x[2] < 0), key=lambda x: (x[1], x[0]))
        into = sorted((x for x in group_lines if x[2] > 0), key=lambda x: (x[1], x[0]))
        taken: set[int] = set()
        for a in out:
            best = None
            for index, b in enumerate(into):
                apart = abs((b[1] - a[1]).days)
                if index in taken or b[0] == a[0] or apart > _BALANCE_PAIR_DAYS:
                    continue
                if best is None or apart < best[0]:
                    best = (apart, index)
            if best is not None and (a in lines or into[best[1]] in lines):
                taken.add(best[1])
                pairs.append((best[0], a, into[best[1]]))
    pairs.sort(key=lambda x: (x[1][1], x[0], x[1][0]))
    keys = sorted(set(booked) | set(held), key=lambda k: (k[0], k[1], k[2] is None, k[2] or ""))
    return {
        "balance_only": [
            {
                "file_account": name,
                "year": year,
                "file_category": category,
                **booked.get((name, year, category), _Tally()).as_dict(),
                "already_imported": held.get((name, year, category), _Tally()).as_dict(),
            }
            for name, year, category in keys
        ],
        "balance_only_largest": [shape(line) for line in largest],
        "balance_only_pairs": [
            {"days_apart": apart, "out": shape(a), "in": shape(b)}
            for apart, a, b in pairs[:_BALANCE_PAIRS]
        ],
        "balance_only_unused": sorted(names - used),
    }


def _oracle_pairs(lines: list[Line], loose: list[Line]) -> list[tuple[int, Any, Any]]:
    """The pairing of ``_oracle_balance_only_report``, verbatim, before the
    cut to ``_BALANCE_PAIRS``."""
    # Opposite lines on two accounts within a week: nearest first, each once.
    by_size: dict[Decimal, list[tuple[str, date_type, Decimal, str | None]]] = {}
    for line in [*lines, *loose]:
        by_size.setdefault(abs(line[2]), []).append(line)
    pairs: list[tuple[int, Any, Any]] = []
    for group_lines in by_size.values():
        out = sorted((x for x in group_lines if x[2] < 0), key=lambda x: (x[1], x[0]))
        into = sorted((x for x in group_lines if x[2] > 0), key=lambda x: (x[1], x[0]))
        taken: set[int] = set()
        for a in out:
            best = None
            for index, b in enumerate(into):
                apart = abs((b[1] - a[1]).days)
                if index in taken or b[0] == a[0] or apart > _BALANCE_PAIR_DAYS:
                    continue
                if best is None or apart < best[0]:
                    best = (apart, index)
            if best is not None and (a in lines or into[best[1]] in lines):
                taken.add(best[1])
                pairs.append((best[0], a, into[best[1]]))
    pairs.sort(key=lambda x: (x[1][1], x[0], x[1][0]))
    return pairs


def _oracle_plan_named_merges(
    pool: list[Transaction],
    named: Mapping[uuid.UUID, uuid.UUID],
    suppressed: matching.LineagePairs,
    *,
    holds: dict[uuid.UUID, matching.TransferHold],
) -> tuple[list[PlannedMerge], set[uuid.UUID]]:
    """The one-leg rows a file import booked for transfers its file links to
    an account whose side the feed brings (#985), each with the opposite row
    on that account: the exact opposite amount in the same currency, posted,
    within the standard window, never a pair a person unlinked or rejected
    and never a row a match holds. Nearest date first, then the earlier
    row; each row pairs once. Signal ``import``: the file named the account,
    which a payee such as "Online transfer", or none, does not."""
    by_account: dict[uuid.UUID, list[Transaction]] = {}
    legs: dict[uuid.UUID, Posting] = {}
    for row in pool:
        leg = matching._real_leg(row)
        if leg is None or row.id in holds:
            continue
        legs[row.id] = leg
        by_account.setdefault(leg.account_id, []).append(row)
    planned: list[PlannedMerge] = []
    taken: set[uuid.UUID] = set()
    for row in pool:
        account_id = named.get(row.id)
        leg = legs.get(row.id)
        if account_id is None or leg is None or row.id in taken:
            continue
        amount = Decimal(leg.amount)
        candidates = [
            other
            for other in by_account.get(account_id, [])
            if other.id not in taken
            and other.id != row.id
            and Decimal(legs[other.id].amount) == -amount
            and legs[other.id].currency.strip() == leg.currency.strip()
            and abs((other.date - row.date).days) <= core_matching.TRANSFER_WINDOW_DAYS
            and (row.id, other.id) not in suppressed
        ]
        if not candidates:
            continue
        best = min(
            candidates,
            key=lambda o: (abs((o.date - row.date).days), o.date, o.created_at, o.id),
        )
        outgoing, incoming = (row, best) if amount < 0 else (best, row)
        planned.append(
            PlannedMerge(
                outgoing=outgoing,
                incoming=incoming,
                rule_id=None,
                gap_days=abs((best.date - row.date).days),
                signal="import",
            )
        )
        taken |= {row.id, best.id}
    return planned, taken


# ---------------------------------------------------------------------------
# The index itself, against a scan
# ---------------------------------------------------------------------------


class TestNearestByDay:
    @settings(max_examples=400, deadline=None)
    @given(
        items=st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=2),  # key
                st.integers(min_value=0, max_value=30),  # day
                st.sampled_from(("A", "B", "C")),  # group
            ),
            max_size=60,
        ),
        queries=st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=2),
                st.integers(min_value=-3, max_value=33),
                st.sampled_from((0, 1, 3, 7, 14)),
                st.sampled_from((None, "A", "B", "C")),
                st.booleans(),  # take what was found
                st.integers(min_value=0, max_value=4),  # skip items whose number % 5 == this
            ),
            max_size=60,
        ),
    )
    def test_it_finds_what_a_scan_finds(
        self,
        items: list[tuple[int, int, str]],
        queries: list[tuple[int, int, int, str | None, bool, int]],
    ) -> None:
        """The free item of the key nearest the day, the earlier day on a
        tie, then the given order; an avoided group and a refused item are
        passed over and stay free."""
        # Within a day, each group's items together (the index's contract).
        given_order = sorted(
            (
                (key, BASE + timedelta(days=day), group, n)
                for n, (key, day, group) in enumerate(items)
            ),
            key=lambda x: (x[1], x[2], x[3]),
        )
        index = NearestByDay(
            ((key, on, (group, n)) for key, on, group, n in given_order),
            group=lambda item: item[0],
        )
        free = list(given_order)
        for key, day, reach, avoid, take, skip_mod in queries:
            on = BASE + timedelta(days=day)
            candidates = [
                (abs((x[1] - on).days), x[1], position, x)
                for position, x in enumerate(free)
                if x[0] == key
                and abs((x[1] - on).days) <= reach
                and x[2] != avoid
                and x[3] % 5 != skip_mod
            ]
            expected = min(candidates, default=None)
            found = index.nearest(
                key, on, reach, avoid=avoid, skip=lambda item, m=skip_mod: item[1] % 5 == m
            )
            if expected is None:
                assert found is None
                continue
            assert found is not None
            assert found.apart == expected[0]
            assert found.item == (expected[3][2], expected[3][3])
            if take:
                found.take()
                free.remove(expected[3])

    def test_discard_takes_an_item_by_name(self) -> None:
        index = NearestByDay(((0, BASE, name) for name in ("x", "y")), ident=lambda name: name)
        index.discard("x")
        index.discard("not indexed")
        found = index.nearest(0, BASE, 0)
        assert found is not None and found.item == "y"

    def test_a_date_at_the_edge_of_the_calendar(self) -> None:
        index = NearestByDay([(0, date.min, "first"), (0, date.max, "last")])
        assert index.nearest(0, date.min, 7) is not None
        assert index.nearest(0, date.max, 7) is not None


# ---------------------------------------------------------------------------
# The balance-only pairs and the whole report, against the oracles
# ---------------------------------------------------------------------------

AMOUNTS = (
    Decimal("5"),
    Decimal("5.00"),
    Decimal("-5"),
    Decimal("-5.00"),
    Decimal("7.25"),
    Decimal("-7.25"),
    Decimal("0"),
)


def _lines(draw_days: int) -> st.SearchStrategy[list[Line]]:
    return st.lists(
        st.tuples(
            st.sampled_from(("A", "B", "C")),
            st.integers(min_value=0, max_value=draw_days).map(lambda d: BASE + timedelta(days=d)),
            st.sampled_from(AMOUNTS),
            st.sampled_from((None, "Adjustment", "Other")),
        ),
        max_size=40,
    )


class TestTheSamePairs:
    @settings(max_examples=600, deadline=None)
    @given(
        days=st.sampled_from((0, 1, 8, 20, 4000)),
        data=st.data(),
    )
    def test_the_pairs_match_the_oracle(self, days: int, data: st.DataObject) -> None:
        lines = data.draw(_lines(days))
        loose = [(a, d, x, None) for a, d, x, _ in data.draw(_lines(days))]
        if data.draw(st.booleans()) and lines:
            # A line in both lists, equal by value: the scan's membership test.
            loose.append((*lines[0][:3], None))
            lines.append((*lines[0][:3], None))
        expected = _oracle_pairs(lines, loose)
        actual = qif_import._balance_only_pairs(lines, loose)
        assert actual == expected

    def test_dense_ties_on_one_day(self) -> None:
        """Every line on one day and one amount: every choice is a tie,
        settled by file account order and then list order."""
        lines = [(name, BASE, Decimal("-5"), "Adjustment") for name in ("B", "A", "C", "A")]
        loose = [(name, BASE, Decimal("5"), None) for name in ("C", "A", "B", "A", "C")]
        assert qif_import._balance_only_pairs(lines, loose) == _oracle_pairs(lines, loose)
        assert len(_oracle_pairs(lines, loose)) == 4

    def test_no_balance_only_line_pairs_nothing(self) -> None:
        loose = [("A", BASE, Decimal("-5"), None), ("B", BASE, Decimal("5"), None)]
        assert _oracle_pairs([], loose) == []
        assert qif_import._balance_only_pairs([], loose) == []

    @settings(max_examples=300, deadline=None)
    @given(data=st.data())
    def test_the_report_matches_the_oracle(self, data: st.DataObject) -> None:
        """The whole report, through the planner's own collection of a file:
        overrides, ``category_map``, balance-only names, rows an earlier
        import holds and split rows."""
        categories = ("Adjustment", "Food", "Reconciliation Adjustments", "Pay", "Bad:", None)
        rows = data.draw(
            st.lists(
                st.tuples(
                    st.sampled_from(("A", "B", "C")),
                    st.integers(min_value=0, max_value=20),
                    st.sampled_from(("-5.00", "5.00", "-7.25", "7.25", "12.00")),
                    st.sampled_from(categories),
                    st.booleans(),  # a split row of two lines
                ),
                min_size=1,
                max_size=30,
            )
        )
        by_account: dict[str, list[str]] = {}
        for account, day, amount, category, split in rows:
            on = BASE + timedelta(days=day)
            text = f"D{on.month}/{on.day}/{on.year}\nT{amount}\nPExample {day}\n"
            if split:
                half = Decimal(amount) / 2
                text += f"SAdjustment\n${half}\nS{category or 'Food'}\n${Decimal(amount) - half}\n"
            elif category is not None:
                text += f"L{category}\n"
            by_account.setdefault(account, []).append(text + "^\n")
        content = "".join(
            f"!Account\nN{name}\nTBank\n^\n!Type:Bank\n" + "".join(texts)
            for name, texts in by_account.items()
        )
        with _test_keys():
            collected = qif_import._collect(core_qif.parse(content), {})
        written: list[_Action] = []
        decisions: _Decisions = {}
        for item in collected.row_items:
            if data.draw(st.booleans()):
                written.append(
                    _FlatCreate(
                        qif_name=item.qif_name,
                        amount=item.amount,
                        date=item.date,
                        payee=None,
                        description="",
                        qif_category=item.qif_category,
                        content_hash=item.content_hash,
                        status=qif_import.core.Status.POSTED,
                    )
                )
            for position, _line in enumerate(_category_lines(item)):
                target = data.draw(st.sampled_from((None, None, ADJUSTMENTS, "expenses.food")))
                if target is not None:
                    decisions[(item.content_hash, position)] = core_overrides.Override(
                        index=0, mode="contains", text="example", category=target
                    )
        names = frozenset(data.draw(st.lists(st.sampled_from(("Adjustment", "Unused")))))
        category_map = qif_import.balance_map(
            data.draw(
                st.dictionaries(
                    st.sampled_from(("Food", "Pay", "Bad:")),
                    st.sampled_from((ADJUSTMENTS, "expenses.other")),
                )
            ),
            names,
        )
        expected = _oracle_balance_only_report(collected, written, decisions, category_map, names)
        actual = qif_import._balance_only_report(collected, written, decisions, category_map, names)
        assert actual == expected


# ---------------------------------------------------------------------------
# The named pairing at commit, against the oracle
# ---------------------------------------------------------------------------

ACCOUNTS = {name: uuid.UUID(int=n + 1) for n, name in enumerate(("A", "B", "C"))}
STAMP = datetime(2025, 3, 1, 12, 0)


def _row(n: int, account: str, day: int, amount: str, currency: str, made: int) -> Any:
    real = SimpleNamespace(
        account=SimpleNamespace(is_virtual=False),
        account_id=ACCOUNTS[account],
        amount=Decimal(amount),
        currency=currency,
    )
    category = SimpleNamespace(account=SimpleNamespace(is_virtual=True))
    return SimpleNamespace(
        id=uuid.UUID(int=1000 + n),
        date=BASE + timedelta(days=day),
        created_at=STAMP + timedelta(minutes=made),
        postings=[category, real],
    )


class _Suppressed:
    """A stand-in for ``matching.LineagePairs``: membership only."""

    def __init__(self, pairs: set[tuple[uuid.UUID, uuid.UUID]]) -> None:
        self.pairs = pairs

    def __contains__(self, pair: tuple[uuid.UUID, uuid.UUID]) -> bool:
        return pair in self.pairs


class TestTheSameNamedMerges:
    @settings(max_examples=600, deadline=None)
    @given(data=st.data())
    def test_named_merges_match_the_oracle(self, data: st.DataObject) -> None:
        specs = data.draw(
            st.lists(
                st.tuples(
                    st.sampled_from(tuple(ACCOUNTS)),
                    st.integers(min_value=0, max_value=12),
                    st.sampled_from(("-5.00", "5.00", "5", "-7.25", "7.25")),
                    st.sampled_from(("USD", "USD ", "EUR")),
                    st.integers(min_value=0, max_value=3),  # created: ties too
                ),
                max_size=40,
            )
        )
        pool = [_row(n, *spec) for n, spec in enumerate(specs)]
        named = {
            row.id: ACCOUNTS[data.draw(st.sampled_from(tuple(ACCOUNTS)))]
            for row in pool
            if data.draw(st.booleans())
        }
        ids = [row.id for row in pool]
        held = set(data.draw(st.lists(st.sampled_from(ids)))) if ids else set()
        suppressed = (
            _Suppressed(
                set(data.draw(st.lists(st.tuples(st.sampled_from(ids), st.sampled_from(ids)))))
            )
            if ids
            else _Suppressed(set())
        )
        holds: dict[Any, Any] = dict.fromkeys(held)
        expected = _oracle_plan_named_merges(pool, named, suppressed, holds=holds)  # type: ignore[arg-type]
        actual = transfers._plan_named_merges(pool, named, suppressed, holds=holds)  # type: ignore[arg-type]
        assert actual == expected


# ---------------------------------------------------------------------------
# Bounds: the shapes that were quadratic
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


def _plan(
    per_side: int, *, category: str | None, days: int = 1, own_amounts: bool = False
) -> tuple[_Collected, list[_Action]]:
    """``per_side`` lines out of A and as many into B, all of one absolute
    amount and every line written, spread over ``days`` days: the shape of
    the review's request (#1006), built without parsing a file. With
    ``own_amounts`` every line has its own absolute amount, so no two can
    pair: the control, which every version handles in linear time."""
    with _test_keys():
        template = qif_import._collect(
            core_qif.parse("!Account\nNA\nTBank\n^\n!Type:Bank\nD3/1/2025\nT-5.00\nPP\n^\n"), {}
        ).row_items[0]
    items = [
        replace(
            template,
            qif_name=account,
            amount=sign * (Decimal(5 + 2 * n + (sign > 0)) if own_amounts else Decimal("5.00")),
            date=BASE + timedelta(days=n % days),
            qif_category=category,
            content_hash=f"{account}{n}",
        )
        for account, sign in (("A", -1), ("B", 1))
        for n in range(per_side)
    ]
    actions: list[_Action] = [
        _FlatCreate(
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
    return _Collected(
        account_names=["A", "B"], row_items=items, groups=[], all_hashes=set()
    ), actions


class TestBounded:
    """Each shape that was quadratic, timed against a control of the same
    size that every version handles in linear time (``tests.bounds``, #1018):
    the fixed code takes about as long for both, the replaced code tens to
    hundreds of times longer for the attack at these sizes. No absolute
    budget, so a busy host fails nothing. Memory is bounded by
    ``tracemalloc`` peaks, which load does not move."""

    def test_uncategorized_lines_are_not_paired_when_nothing_is_balance_only(self) -> None:
        """No balance-only line: nothing can be listed, so nothing is
        compared, whatever the file holds."""
        report = qif_import._balance_only_report
        attack = _plan(20_000, category=None)
        control = _plan(20_000, category=None, own_amounts=True)
        assert report(*attack, {}, {}, frozenset())["balance_only_pairs"] == []
        # Measured: about 1x (the replaced code: hundreds of times).
        bounds.assert_like_control(
            lambda: report(*attack, {}, {}, frozenset()),
            lambda: report(*control, {}, {}, frozenset()),
            what="20,000 lines a side of one amount",
        )
        collected, actions = _plan(100_000, category=None, days=3_000)
        result, _, peak = _measured(lambda: report(collected, actions, {}, {}, frozenset()))
        assert result["balance_only_pairs"] == []
        # Measured: about 25 MiB.
        assert peak < 128, f"{peak:.0f} MiB for 100,000 lines a side"

    def test_balance_only_lines_pair_in_linear_time(self) -> None:
        """Every line balance-only, one amount: each outgoing line pairs,
        so the index skips every incoming line taken before it."""
        names = frozenset({"Adjustment"})
        category_map = qif_import.balance_map({}, names)
        report = qif_import._balance_only_report
        attack = _plan(8_000, category="Adjustment")
        control = _plan(8_000, category="Adjustment", own_amounts=True)
        assert len(report(*attack, {}, category_map, names)["balance_only_pairs"]) == 20
        # Measured: about 1x (the replaced code: about 300x).
        bounds.assert_like_control(
            lambda: report(*attack, {}, category_map, names),
            lambda: report(*control, {}, category_map, names),
            what="8,000 balance-only lines a side of one amount",
        )
        collected, actions = _plan(100_000, category="Adjustment", days=3_000)
        result, _, peak = _measured(lambda: report(collected, actions, {}, category_map, names))
        assert len(result["balance_only_pairs"]) == _BALANCE_PAIRS
        # Measured: about 65 MiB.
        assert peak < 384, f"{peak:.0f} MiB for 100,000 lines a side"

    def test_the_category_map_is_not_copied_per_line(self) -> None:
        """Categorized lines and the largest map a request may bring: the
        map was copied once per line (rows times entries). The control is
        the same lines with no map."""
        names = frozenset(f"Name {i}" for i in range(core_qif.MAX_FILE_CATEGORIES))
        category_map = qif_import.balance_map(
            {f"Category {i}": "expenses.other" for i in range(core_qif.MAX_FILE_CATEGORIES)},
            names,
        )
        collected, actions = _plan(20_000, category="Food")
        report = qif_import._balance_only_report
        assert report(collected, actions, {}, category_map, names)["balance_only"] == []
        # Measured: about 1x (the replaced code: about 30x).
        bounds.assert_like_control(
            lambda: report(collected, actions, {}, category_map, names),
            lambda: report(collected, actions, {}, {}, frozenset()),
            what="40,000 lines under 40,000 map entries",
        )

    def test_the_named_pairing_is_linear(self) -> None:
        """One-leg rows each naming an account whose pool holds as many rows
        of other amounts: each row scanned the whole pool. The control names
        an account that holds none."""

        def pool_of(n: int) -> list[Any]:
            pool = [_row(i, "A", i % 300, f"-{900 + i}.00", "USD", i) for i in range(n)]
            pool += [_row(n + i, "B", i % 1500, f"{10 + i % 7}.00", "USD", i) for i in range(n)]
            return pool

        def plan(pool: list[Any], named_account: str) -> int:
            n = len(pool) // 2
            named = {row.id: ACCOUNTS[named_account] for row in pool[:n]}
            planned, _ = transfers._plan_named_merges(
                pool,
                named,
                matching.NO_PAIRS,
                holds={},  # type: ignore[arg-type]
            )
            return len(planned)

        pool = pool_of(5_000)
        assert plan(pool, "B") == 0
        # Measured: about 1x (the replaced code: about 150x).
        bounds.assert_like_control(
            lambda: plan(pool, "B"),
            lambda: plan(pool, "C"),
            what="5,000 one-leg rows against 5,000 on the named account",
        )
        big = pool_of(20_000)
        paired, _, peak = _measured(lambda: plan(big, "B"))
        assert paired == 0
        # Measured: about 25 MiB.
        assert peak < 256, f"{peak:.0f} MiB for 20,000 rows against 20,000"
