"""Transfer pairing in core (DESIGN §5): the greedy opposite-amount pairing
that the auto-link plan, the candidate list and the inbox cards share
(#386 review, item 12).

The pairing used to rescan, and re-sort, every incoming row for every
outgoing row — quadratic, and paid twice per pass once the candidate cards
were synced after the plan. It now looks only at incoming rows of the
matching amount. The output must not change: the property below compares
it with the previous algorithm, kept here verbatim as the reference.

Pure functions, no database.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from purser.core import matching as core_matching
from purser.core.matching import MatchInput, PairWindow, TransferCandidate


def _reference_pairs(
    transactions: list[MatchInput], *, window: PairWindow | int
) -> list[TransferCandidate]:
    """``detect_transfer_pairs`` as a full scan: outgoing rows by date, each
    taking the free fitting incoming row nearest in date, then the earlier
    date, then the order given (decision 205; it took the earliest date
    before)."""
    candidates: list[TransferCandidate] = []
    outs = [t for t in transactions if t.amount < 0]
    ins = sorted((t for t in transactions if t.amount > 0), key=lambda t: t.date)
    used: set[UUID] = set()
    for out in sorted(outs, key=lambda t: t.date):
        fits = []
        for position, inc in enumerate(ins):
            if inc.id in used or not core_matching._may_pair(out, inc):
                continue
            if inc.amount != -out.amount:
                continue
            limit = window if isinstance(window, int) else window(out, inc)
            if limit is None:
                continue
            gap = abs((inc.date - out.date).days)
            if gap <= min(limit, core_matching.TRANSFER_WINDOW_MAX_DAYS):
                fits.append((gap, position, inc))
        if fits:
            gap, _, inc = min(fits, key=lambda f: (f[0], f[1]))
            candidates.append(
                TransferCandidate(
                    outgoing_id=out.id, incoming_id=inc.id, amount=inc.amount, date_gap_days=gap
                )
            )
            used.add(inc.id)
    return candidates


DAY0 = date(2026, 3, 2)
ACCOUNTS = [uuid.UUID(int=n) for n in range(1, 4)]
# Equal values written differently ("40" and "40.00") must still pair.
MAGNITUDES = [Decimal("40"), Decimal("40.00"), Decimal("125.50"), Decimal("9.99")]


@st.composite
def _rows(draw: st.DrawFn) -> list[MatchInput]:
    count = draw(st.integers(min_value=0, max_value=24))
    rows = []
    for _ in range(count):
        account = draw(st.sampled_from([*ACCOUNTS, None]))
        held_for = draw(st.sampled_from([None, None, None, *ACCOUNTS]))
        rows.append(
            MatchInput(
                id=draw(st.uuids()),
                date=DAY0 + timedelta(days=draw(st.integers(min_value=0, max_value=20))),
                amount=draw(st.sampled_from(MAGNITUDES)) * draw(st.sampled_from([1, -1])),
                normalized_payee="",
                account_id=account,
                pair_account_id=held_for,
            )
        )
    return rows


def _uneven_window(out: MatchInput, inc: MatchInput) -> int | None:
    """A per-pair window like the widened stage's: some pairs ruled out,
    others given their own limit — a pure function of the pair."""
    key = (out.date.toordinal() + 3 * inc.date.toordinal()) % 9
    return None if key == 0 else key


class TestBucketedPairing:
    @settings(max_examples=300)
    @given(rows=_rows(), widened=st.booleans())
    def test_it_pairs_exactly_as_the_full_scan_did(
        self, rows: list[MatchInput], widened: bool
    ) -> None:
        window: PairWindow | int = _uneven_window if widened else 3

        assert core_matching.detect_transfer_pairs(rows, window=window) == _reference_pairs(
            rows, window=window
        )

    def test_it_only_considers_rows_of_the_matching_amount(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """300 same-day transfers of distinct amounts, the incoming rows
        listed in reverse: a full scan weighs each outgoing row against every
        incoming row before its own (~45,000 checks); the buckets weigh it
        against its counterpart alone."""
        amounts = [Decimal(n + 1).scaleb(-2) + Decimal("10") for n in range(300)]
        rows = [MatchInput(uuid.uuid4(), DAY0, -a, "", ACCOUNTS[0]) for a in amounts]
        rows += [MatchInput(uuid.uuid4(), DAY0, a, "", ACCOUNTS[1]) for a in reversed(amounts)]
        calls = 0
        real = core_matching._may_pair

        def counting(out: MatchInput, inc: MatchInput) -> bool:
            nonlocal calls
            calls += 1
            return real(out, inc)

        monkeypatch.setattr(core_matching, "_may_pair", counting)

        pairs = core_matching.detect_transfer_pairs(rows, window=3)

        assert len(pairs) == 300
        assert calls <= 2 * 300


@st.composite
def _same_amount_history(draw: st.DrawFn) -> list[MatchInput]:
    """Years of rows that share one or two round amounts — a monthly
    savings sweep, a fixed card payment — the bucket the binary search
    enters instead of scanning (#386 review round 2, item 10)."""
    count = draw(st.integers(min_value=0, max_value=60))
    amounts = draw(st.sampled_from([[Decimal("500")], [Decimal("500"), Decimal("500.00")]]))
    rows = []
    for _ in range(count):
        rows.append(
            MatchInput(
                id=draw(st.uuids()),
                date=DAY0 + timedelta(days=draw(st.integers(min_value=0, max_value=1500))),
                amount=draw(st.sampled_from(amounts)) * draw(st.sampled_from([1, -1])),
                normalized_payee="",
                account_id=draw(st.sampled_from([*ACCOUNTS, None])),
                pair_account_id=draw(st.sampled_from([None, None, None, *ACCOUNTS])),
            )
        )
    return rows


def _widest_window(out: MatchInput, inc: MatchInput) -> int | None:
    """Per-pair windows up to the widest a rule may declare (decision 66)."""
    key = (out.date.toordinal() + 5 * inc.date.toordinal()) % 16
    return None if key == 15 else key


class TestTheBucketsDateWindow:
    @settings(max_examples=300)
    @given(rows=_same_amount_history(), widened=st.booleans())
    def test_it_pairs_exactly_as_the_full_scan_did(
        self, rows: list[MatchInput], widened: bool
    ) -> None:
        window: PairWindow | int = _widest_window if widened else 5

        assert core_matching.detect_transfer_pairs(rows, window=window) == _reference_pairs(
            rows, window=window
        )

    def test_a_common_amount_looks_only_at_nearby_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ten years of a monthly 500.00 deposit, and as many 500.00
        withdrawals, each 20 days after a deposit: no two are a transfer.
        The bucket holds all 120 deposits; walking it, each withdrawal would
        weigh every deposit (14,400 checks). Entered by binary search, each
        weighs only the deposits within the widest window of it."""
        rows: list[MatchInput] = []
        for month in range(120):
            deposit = DAY0 + timedelta(days=30 * month)
            rows.append(MatchInput(uuid.uuid4(), deposit, Decimal("500"), "", ACCOUNTS[1]))
            rows.append(
                MatchInput(
                    uuid.uuid4(), deposit + timedelta(days=20), Decimal("-500"), "", ACCOUNTS[0]
                )
            )
        calls = 0
        real = core_matching._may_pair

        def counting(out: MatchInput, inc: MatchInput) -> bool:
            nonlocal calls
            calls += 1
            return real(out, inc)

        monkeypatch.setattr(core_matching, "_may_pair", counting)

        assert core_matching.detect_transfer_pairs(rows, window=7) == []
        assert calls <= 2 * 120

    def test_a_window_wider_than_the_widest_is_clamped(self) -> None:
        """No pair is ever farther apart than TRANSFER_WINDOW_MAX_DAYS, even
        when a window function asks for more."""
        out = MatchInput(uuid.uuid4(), DAY0, Decimal("-500"), "", ACCOUNTS[0])
        far = MatchInput(
            uuid.uuid4(),
            DAY0 + timedelta(days=core_matching.TRANSFER_WINDOW_MAX_DAYS + 1),
            Decimal("500"),
            "",
            ACCOUNTS[1],
        )

        assert core_matching.detect_transfer_pairs([out, far], window=lambda o, i: 365) == []


# --------------------------------------------------------------------------
# The household window and the recommendation band (#798, decision 195)
# --------------------------------------------------------------------------


def _declared(out: MatchInput, inc: MatchInput) -> int | None:
    """A rule's declared reach: 10 days on some pairs, none on the rest."""
    return 10 if (out.date.toordinal() + 7 * inc.date.toordinal()) % 5 == 1 else None


@st.composite
def _waiting(draw: st.DrawFn, rows: list[MatchInput]) -> frozenset[UUID]:
    """Some rows still pending."""
    return frozenset(r.id for r in rows if draw(st.booleans()))


QUIET = settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])


class TestTheStages:
    @QUIET
    @given(rows=_rows(), days=st.integers(min_value=0, max_value=7), data=st.data())
    def test_a_row_is_in_at_most_one_pair(
        self, rows: list[MatchInput], days: int, data: st.DataObject
    ) -> None:
        wait = data.draw(_waiting(rows))
        pairs = core_matching.pair_in_stages(
            rows, stages=[days, _declared, core_matching.TRANSFER_RECOMMEND_DAYS], wait=wait
        )
        ids = [i for p in pairs for i in (p.outgoing_id, p.incoming_id)]
        assert len(ids) == len(set(ids))

    @QUIET
    @given(rows=_rows(), days=st.integers(min_value=0, max_value=7), data=st.data())
    def test_a_later_stage_never_changes_what_an_earlier_one_decides(
        self, rows: list[MatchInput], days: int, data: st.DataObject
    ) -> None:
        """The household window's pairs are the same with or without the
        later stages; every later pair is farther apart than the window and
        within its own stage's reach."""
        wait = data.draw(_waiting(rows))
        window = core_matching.pair_in_stages(rows, stages=[days], wait=wait)
        declared = core_matching.pair_in_stages(rows, stages=[days, _declared], wait=wait)
        full = core_matching.pair_in_stages(
            rows, stages=[days, _declared, core_matching.TRANSFER_RECOMMEND_DAYS], wait=wait
        )
        assert declared[: len(window)] == window
        assert full[: len(declared)] == declared
        by_id = {r.id: r for r in rows}
        for pair in declared[len(window) :]:
            limit = _declared(by_id[pair.outgoing_id], by_id[pair.incoming_id])
            assert limit is not None and days < pair.date_gap_days <= limit
        for pair in full[len(declared) :]:
            assert days < pair.date_gap_days <= core_matching.TRANSFER_RECOMMEND_DAYS

    @QUIET
    @given(rows=_rows(), days=st.integers(min_value=0, max_value=7), data=st.data())
    def test_a_pending_row_never_takes_a_posted_rows_counterpart_in_a_stage(
        self, rows: list[MatchInput], days: int, data: st.DataObject
    ) -> None:
        """Within each stage the posted rows pair first (#386): the window's
        posted pairs are those of the posted rows alone."""
        wait = data.draw(_waiting(rows))
        posted = [r for r in rows if r.id not in wait]
        window = core_matching.pair_in_stages(rows, stages=[days], wait=wait)
        assert [
            p for p in window if p.outgoing_id not in wait and p.incoming_id not in wait
        ] == core_matching.detect_transfer_pairs(posted, window=days)

    @QUIET
    @given(rows=_rows(), days=st.integers(min_value=0, max_value=7), seed=st.randoms())
    def test_the_pairs_are_the_same_for_the_same_pool(
        self, rows: list[MatchInput], days: int, seed: Any
    ) -> None:
        """Determinism: the pool is read in one order, (date, created_at,
        id), so the same rows give the same pairs however they were listed.
        Rows that arrive across passes can still pair differently, as they
        did before the window was a setting (a pass links what it sees)."""

        def canonical(xs: list[MatchInput]) -> list[MatchInput]:
            return sorted(xs, key=lambda r: (r.date, r.id))

        shuffled = list(rows)
        seed.shuffle(shuffled)
        stages = [days, _declared, core_matching.TRANSFER_RECOMMEND_DAYS]
        assert core_matching.pair_in_stages(
            canonical(shuffled), stages=stages
        ) == core_matching.pair_in_stages(canonical(rows), stages=stages)

    def test_a_pending_partner_inside_the_window_wins_over_a_posted_one_in_the_band(
        self,
    ) -> None:
        """The review's case: the checking row's partner one day away is
        still pending, another six days away has posted. The window's pending
        pair is the candidate; the band offers nothing."""
        out = MatchInput(uuid.uuid4(), DAY0, Decimal("-90"), "", ACCOUNTS[0])
        pending = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=1), Decimal("90"), "", ACCOUNTS[1])
        posted = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=6), Decimal("90"), "", ACCOUNTS[1])
        (pair,) = core_matching.pair_in_stages(
            [out, pending, posted],
            stages=[5, core_matching.TRANSFER_RECOMMEND_DAYS],
            wait={pending.id},
        )
        assert (pair.incoming_id, pair.date_gap_days) == (pending.id, 1)

    def test_a_declared_pair_comes_before_the_band(self) -> None:
        """The review's S2 case: a rule declares checking <-> card for 10
        days; savings (undeclared) is 6 days away, the card 9. The declared
        stage takes the card row first, the pair "when certain" links."""
        out = MatchInput(uuid.uuid4(), DAY0, Decimal("-44"), "", ACCOUNTS[0])
        savings = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=6), Decimal("44"), "", ACCOUNTS[2])
        card = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=9), Decimal("44"), "", ACCOUNTS[1])

        def declared(o: MatchInput, i: MatchInput) -> int | None:
            return 10 if {o.account_id, i.account_id} == {ACCOUNTS[0], ACCOUNTS[1]} else None

        (pair,) = core_matching.pair_in_stages(
            [out, savings, card], stages=[5, declared, core_matching.TRANSFER_RECOMMEND_DAYS]
        )
        assert pair.incoming_id == card.id

    def test_the_issues_case(self) -> None:
        """Four days apart: in the default window (5), outside the old 3."""
        out = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=4), Decimal("-120"), "", ACCOUNTS[0])
        inc = MatchInput(uuid.uuid4(), DAY0, Decimal("120"), "", ACCOUNTS[1])
        default = core_matching.TRANSFER_WINDOW_DEFAULT_DAYS
        assert core_matching.pair_in_stages([inc, out], stages=[default])[0].date_gap_days == 4
        assert core_matching.pair_in_stages([inc, out], stages=[3]) == []


# --------------------------------------------------------------------------
# Two candidates (decision 205): every fit is listed, only a sole fit is certain
# --------------------------------------------------------------------------


class TestTwoCandidates:
    @QUIET
    @given(rows=_rows(), days=st.integers(min_value=0, max_value=7), seed=st.randoms())
    def test_the_certain_pairs_do_not_depend_on_the_order_rows_arrive(
        self, rows: list[MatchInput], days: int, seed: Any
    ) -> None:
        """No canonical sort here: rows listed in any order (creation order
        on a same-day tie included) give the same fits and the same certain
        pairs."""
        shuffled = list(rows)
        seed.shuffle(shuffled)

        def outcome(xs: list[MatchInput]) -> tuple[set[Any], set[Any]]:
            fits = core_matching.exact_fits(xs, window=days)
            return (
                {(f.outgoing_id, f.incoming_id) for f in fits},
                {(f.outgoing_id, f.incoming_id) for f in core_matching.sole_fits(fits)},
            )

        assert outcome(shuffled) == outcome(rows)

    @QUIET
    @given(rows=_rows(), days=st.integers(min_value=0, max_value=7))
    def test_a_certain_pair_is_the_only_fit_of_both_rows(
        self, rows: list[MatchInput], days: int
    ) -> None:
        fits = core_matching.exact_fits(rows, window=days)
        for pair in core_matching.sole_fits(fits):
            others = [
                f
                for f in fits
                if f != pair
                and {f.outgoing_id, f.incoming_id} & {pair.outgoing_id, pair.incoming_id}
            ]
            assert others == []
        # Every fit is within the window, exactly opposite, on two accounts.
        by_id = {r.id: r for r in rows}
        for fit in fits:
            out, inc = by_id[fit.outgoing_id], by_id[fit.incoming_id]
            assert inc.amount == -out.amount and fit.date_gap_days <= days
            assert core_matching._may_pair(out, inc)

    def test_a_same_day_tie_is_two_candidates_not_a_link(self) -> None:
        out = MatchInput(uuid.uuid4(), DAY0, Decimal("-50"), "", ACCOUNTS[0])
        first = MatchInput(uuid.uuid4(), DAY0, Decimal("50"), "", ACCOUNTS[1])
        second = MatchInput(uuid.uuid4(), DAY0, Decimal("50"), "", ACCOUNTS[2])
        for rows in ([out, first, second], [out, second, first]):
            fits = core_matching.exact_fits(rows, window=5)
            assert {f.incoming_id for f in fits} == {first.id, second.id}
            assert core_matching.sole_fits(fits) == []

    def test_the_nearest_date_is_offered_first(self) -> None:
        out = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=4), Decimal("-80"), "", ACCOUNTS[0])
        earlier = MatchInput(uuid.uuid4(), DAY0, Decimal("80"), "", ACCOUNTS[1])
        nearer = MatchInput(uuid.uuid4(), DAY0 + timedelta(days=6), Decimal("80"), "", ACCOUNTS[2])
        fits = core_matching.exact_fits([out, earlier, nearer], window=5)
        assert [f.incoming_id for f in fits] == [nearer.id, earlier.id]
        (pair,) = core_matching.detect_transfer_pairs([out, earlier, nearer], window=5)
        assert pair.incoming_id == nearer.id

    def test_sole_pairs_is_a_function_of_the_set(self) -> None:
        pairs = [("a", 1), ("a", 2), ("b", 3), ("c", 3), ("d", 4)]
        assert core_matching.sole_pairs(pairs) == {("d", 4)}
        assert core_matching.sole_pairs(list(reversed(pairs))) == {("d", 4)}
