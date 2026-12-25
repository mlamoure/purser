"""What decides a match (#1622, decision 456, DESIGN 5.5 and 5.6).

A bank row that meets all three of a schedule's criteria matches on its own
when nothing competes for the pair; one that misses some may be suggested.
The score orders, and decides nothing. An open card is as much a rival as a
free row, so leaving one unanswered never settles a question. A match a
person undoes is not made again, however its bank line goes on.

Synthetic data only; dates from the pinned clock (#533); money is Decimal
(guardrail 1).
"""

import itertools
import uuid
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser import appsettings, categorize, due_entries, ledger, lineage, matching
from purser.core import criteria
from purser.core import matching as core_matching
from purser.core.matching import Agreement, AmountMatch, BankText, PayeeRule, Tier
from purser.feed import reconcile
from purser.models import Account, ApiToken, Connection, Match, Schedule, Transaction
from tests.conftest import reset_db, today
from tests.test_matching_concurrency import BILLS, CHECKING, Bills, _token
from tests.test_two_bills_one_row import (
    Live,
    _bank,
    _commit_pass,
    _end_state,
    _live,
    _pass_in,
    _session,
    _settle,
)

OTHER = "expenses.other"
DUE = date(2031, 3, 15)
SCHEDULED = st.sampled_from(["-45.00", "-15.99", "-16.50"])
WORDS = st.sampled_from(["Example Gas", "Example Gas Plus", "Example Water"])
MODES = st.sampled_from(["exact", "any"])
EDIT_WORDS = ("example water", "corner shop", "elsewhere")
BILL = st.tuples(SCHEDULED, WORDS, st.integers(0, 1), MODES)
ROW = st.tuples(SCHEDULED, WORDS, st.integers(-1, 5))
SERVICE = settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _open_of(session: Session, schedule_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """The schedules' open occurrences, in the order of the schedules."""
    rows = session.scalars(
        select(Transaction)
        .where(Transaction.schedule_id.in_(schedule_ids), due_entries.open_clause())
        .order_by(Transaction.date, Transaction.id)
    ).all()
    return [tx.id for schedule_id in schedule_ids for tx in rows if tx.schedule_id == schedule_id]


def _bill(
    amount: str,
    payee: str | None,
    days: int = 0,
    mode: str = "exact",
    *,
    account: str = CHECKING,
    rrule: str | None = None,
    **fields: Any,
) -> uuid.UUID:
    """The first occurrence of a schedule, a one-time one without ``rrule``."""
    from purser import schedules

    with _session() as session:
        schedule = schedules.create_schedule(
            session,
            account_ref=account,
            rrule=rrule,
            once=rrule is None,
            dtstart=today() + timedelta(days=days),
            amount_type="fixed",
            amount=Decimal(amount),
            amount_match=mode,
            payee_name=payee,
            category_path=None if "counterparty_account_ref" in fields else BILLS,
            token=None,
            **fields,
        )
        assert isinstance(schedule, schedules.Schedule)
        session.commit()
        return _open_of(session, [schedule.id])[0]


def _reasons() -> dict[tuple[uuid.UUID, uuid.UUID], str | None]:
    with _session() as session:
        return {
            (m.expected_id, m.posted_id): m.review_reason
            for m in session.scalars(select(Match).where(Match.state == "proposed"))
        }


def _card(expected: uuid.UUID, row: uuid.UUID, reason: str = "difference") -> uuid.UUID:
    """The matcher's own open card on a pair."""
    with _session() as session:
        match_id = matching.propose_pair(
            session,
            expected=matching._load_tx(session, expected),
            posted=matching._load_tx(session, row),
            reason=reason,
            actor_token_id=None,
            via="test",
        ).id
        session.commit()
        return match_id


# --------------------------------------------------------------------------
# What a row is worth (pure)
# --------------------------------------------------------------------------

CENTS = st.integers(min_value=1, max_value=50_000).map(lambda c: Decimal(c) / 100)
OPTIONS = st.one_of(
    st.just(AmountMatch(mode="exact")),
    st.just(AmountMatch(mode="any")),
    st.builds(lambda amount: AmountMatch(mode="within", amount=amount), CENTS),
)


@given(
    option=OPTIONS,
    expected=CENTS,
    bank=CENTS,
    text=st.booleans(),
    on_time=st.booleans(),
)
def test_what_a_row_is_worth(
    option: AmountMatch, expected: Decimal, bank: Decimal, text: bool, on_time: bool
) -> None:
    amount = criteria.amount_agrees(option, -expected, -bank)
    found = Agreement(bank_text=text, amount=amount, date=on_time)
    worth = criteria.tier(option, found, variance=expected - bank)
    assert (worth is Tier.AUTO) == (text and amount and on_time)
    if worth is not Tier.AUTO:
        # Under ``any`` the amount says something only when it is the very one.
        says = amount and (option.mode != "any" or expected == bank)
        assert (worth is Tier.PROPOSED) == (text or (says and on_time))
    if not text and not amount:
        assert worth is Tier.NONE  # a date alone is never enough


@given(
    expected=CENTS,
    bank=CENTS,
    allowed=CENTS,
    more=CENTS,
    days=st.integers(0, 5),
    wider=st.integers(0, 5),
    gap=st.integers(0, 6),
    texts=st.lists(st.sampled_from(["city", "water", "power co"]), min_size=1, max_size=3),
)
def test_widening_a_criterion_never_loses_a_row(
    expected: Decimal,
    bank: Decimal,
    allowed: Decimal,
    more: Decimal,
    days: int,
    wider: int,
    gap: int,
    texts: list[str],
) -> None:
    def check(names: list[str], mode: str, amount: Decimal | None, within: int) -> Agreement:
        rule = PayeeRule("contains", tuple(BankText(name) for name in names))
        return criteria.check(
            criteria.Criteria(rule, None, AmountMatch(mode=mode, amount=amount, days=within)),
            expected_amount=-expected,
            due=DUE,
            row=criteria.BankRow(None, "ACH CITY WATER", -bank, DUE + timedelta(days=gap)),
        )

    narrow = check(texts[:1], "within", allowed, days)
    for wide in (
        check(texts, "within", allowed + more, max(days, wider)),
        check(texts, "any", None, max(days, wider)),
    ):
        assert wide.bank_text or not narrow.bank_text
        assert wide.amount or not narrow.amount
        assert wide.date or not narrow.date


# --------------------------------------------------------------------------
# What matches on its own: exactly what has no rival
# --------------------------------------------------------------------------


ACCOUNTS = {"checking": CHECKING, "savings": "assets.savings"}
# A transfer from Checking to Savings and what can share its bank rows: a
# schedule on either account alone, and another transfer.
TRANSFER_ENTRY = st.tuples(st.sampled_from(["transfer", "out", "in"]), st.integers(0, 1), MODES)
# (account, amount, whether the text names the transfer, days from today)
TRANSFER_ROW = st.tuples(
    st.sampled_from(["checking", "savings"]),
    st.sampled_from(["100.00"] * 4 + ["120.00"]),
    st.sampled_from([True] * 4 + [False]),
    st.sampled_from([0, 1, 2, 3, 4]),
)
UNCATEGORIZED = "expenses.uncategorized"
TEXTS = {"checking": "Online to Savings", "savings": "Transfer from Checking"}


def _savings() -> None:
    """Two accounts whose banks both send rows, so a transfer's first bank
    row can match it."""
    with _session() as session:
        connection = Connection()
        session.add(connection)
        ledger.create_account(
            session, name="Savings", type_="savings", path=ACCOUNTS["savings"], actor_token_id=None
        )
        session.flush()
        for account in session.scalars(select(Account).where(Account.path.in_(ACCOUNTS.values()))):
            account.connection_id = connection.id
            account.external_id = account.path
        ledger.ensure_category_path(session, UNCATEGORIZED, actor_token_id=None)
        session.commit()


def _transfer_entry(
    kind: str,
    days: int = 0,
    mode: str = "exact",
    policy: str = "auto_post",
    rrule: str | None = None,
) -> uuid.UUID:
    """The occurrence of a one-time transfer of 100.00, or of a schedule on
    one of its accounts whose payee the bank's text there has."""
    if kind == "transfer":
        return _bill(
            "-100.00",
            None,
            days,
            mode,
            counterparty_account_ref=ACCOUNTS["savings"],
            autopost_policy="wait_for_match",
            rrule=rrule,
        )
    side = "checking" if kind == "out" else "savings"
    amount = "-100.00" if kind == "out" else "100.00"
    return _bill(
        amount,
        TEXTS[side],
        days,
        mode,
        account=ACCOUNTS[side],
        autopost_policy=policy,
        rrule=rrule,
    )


def _side(side: str, amount: str = "100.00", named: bool = True, days: int = 0) -> uuid.UUID:
    """A bank row on one side of the transfer, in no category anyone chose:
    a chosen one would hold the match back (DESIGN 5.7)."""
    return _bank(
        f"-{amount}" if side == "checking" else amount,
        TEXTS[side] if named else "Corner Shop",
        days,
        account=ACCOUNTS[side],
        category=UNCATEGORIZED,
    )


def _sure(session: Session, entries: list[uuid.UUID], rows: list[uuid.UUID]) -> dict[Any, set[Any]]:
    """The open occurrences that match on their own, each with the rows that
    meet every criterion, read without the pass: no account has two such
    rows, and no other occurrence is met by one of them. A row a confirmed
    match has counts for nothing."""
    settled = {p for _, p, state in _live(session) if state == "confirmed"}
    meets: dict[uuid.UUID, set[uuid.UUID]] = {}
    account_of = {}
    for row_id in rows:
        row = matching._load_tx(session, row_id)
        account_of[row_id] = next(p.account_id for p in matching._real_legs(row))
        for entry in entries:
            if row_id in settled or not due_entries.is_open(session.get_one(Transaction, entry)):
                continue
            claim = matching._claim(session, matching._load_tx(session, entry), row)
            if claim is not None and claim.tier is Tier.AUTO:
                meets.setdefault(entry, set()).add(row_id)
    return {
        entry: own
        for entry, own in meets.items()
        if len({account_of[row] for row in own}) == len(own)
        and not any(own & theirs for other, theirs in meets.items() if other != entry)
    }


def _confirmed(state: Live) -> Live:
    return {pair for pair in state if pair[2] == "confirmed"}


def _agrees(state: Live, sure: dict[Any, set[Any]]) -> bool:
    """Exactly the sure occurrences matched, each with a row of its own."""
    matched = {expected: row for expected, row, _ in _confirmed(state)}
    return matched.keys() == sure.keys() and all(matched[e] in sure[e] for e in matched)


def _world(kind: str, draw: st.DataObject) -> tuple[list[Callable[[], uuid.UUID]], ...]:
    """What makes each occurrence and each bank row of a small ledger."""
    Bills()
    if kind == "bills":
        bills = draw.draw(st.lists(BILL, min_size=1, max_size=3))
        rows = draw.draw(st.lists(ROW, min_size=1, max_size=4))
        return [partial(_bill, *bill) for bill in bills], [partial(_bank, *row) for row in rows]
    _savings()
    entries = [
        ("transfer", 0, "exact"),
        *draw.draw(st.lists(TRANSFER_ENTRY, min_size=1, max_size=2)),
    ]
    sides = draw.draw(st.lists(TRANSFER_ROW, min_size=2, max_size=4))
    return [partial(_transfer_entry, *e) for e in entries], [partial(_side, *row) for row in sides]


@pytest.mark.parametrize("kind", ["bills", "transfers"])
@SERVICE
@given(data=st.data())
def test_an_occurrence_matches_on_its_own_exactly_when_nothing_competes(
    migrated_engine: Engine, kind: str, data: st.DataObject
) -> None:
    """So neither the order occurrences are decided in, nor the weights of
    the score and with them the row that ranks first, can change what
    matches. A transfer's two sides, one row on each account, do not
    compete."""
    reset_db(migrated_engine)
    entries, rows = _world(kind, data)
    entry_ids = [enter() for enter in entries]
    row_ids = [arrive() for arrive in rows]
    with _session() as session:
        sure = _sure(session, entry_ids, row_ids)
    weights = [("0.45", "0.35", "0.20"), ("0.05", "0.05", "0.90"), ("0.10", "0.80", "0.10")]
    for order in itertools.permutations(entry_ids):
        for payee, near, amount in weights:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(core_matching, "WEIGHT_PAYEE", Decimal(payee))
                patch.setattr(core_matching, "WEIGHT_DATE", Decimal(near))
                patch.setattr(core_matching, "WEIGHT_AMOUNT", Decimal(amount))
                assert _agrees(_end_state(list(order)), sure)


@pytest.mark.parametrize("kind", ["bills", "transfers"])
@SERVICE
@given(data=st.data(), carded=st.sampled_from([1, 2, 0]))
def test_an_open_card_never_makes_a_pair_match(
    migrated_engine: Engine, kind: str, data: st.DataObject, carded: int
) -> None:
    """Rows arrive one at a time, each followed by a pass that can leave
    cards behind, the first of them on cards already: what a pass matches is
    only ever what had no rival, the cards counted as rivals."""
    reset_db(migrated_engine)
    entries, rows = _world(kind, data)
    entry_ids = [enter() for enter in entries]
    row_ids: list[uuid.UUID] = []
    for number, arrive in enumerate(rows):
        row_ids.append(arrive())
        with _session() as session:
            held = {expected for expected, _, _ in _live(session)}
            takes = [
                entry
                for entry in entry_ids
                if entry not in held
                and due_entries.is_open(session.get_one(Transaction, entry))
                and matching._claim(
                    session,
                    matching._load_tx(session, entry),
                    matching._load_tx(session, row_ids[-1]),
                )
                is not None
            ]
        if number < carded and takes:
            _card(takes[-1], row_ids[-1])
        with _session() as session:
            sure = _sure(session, entry_ids, row_ids)
            before = _confirmed(_live(session))
            _pass_in(session, entry_ids)
            for expected, row, _ in _confirmed(_live(session)) - before:
                assert row in sure.get(expected, set())
            session.commit()


def _texts(*words: str) -> list[dict[str, Any]]:
    return [{"payee_match": "contains", "payee_match_texts": [BankText(w)]} for w in words]


# What a person changes on a schedule between two passes: its bank text, to
# one some rows have or one none has, or another criterion; or its dates and
# whether it runs at all, which voids what it had planned.
EDITS: dict[str, list[dict[str, Any]]] = {
    "bills": [
        *_texts(*EDIT_WORDS),
        {"payee_name": "Corner Shop"},
        {"amount_match": "any"},
        {"amount_match": "exact"},
        {"amount": Decimal("-50.00")},
        {"match_days": 0},
    ],
    "transfers": [
        *_texts("online", "transfer from", "elsewhere"),
        {"amount_match": "any"},
        {"match_days": 0},
    ],
}
STOPS = ["move", "pause", "restart", "end"]
REPEATS = st.sampled_from([None, None, "FREQ=WEEKLY"])


def _alike(kind: str, draw: st.DataObject) -> tuple[list[Callable[[], uuid.UUID]], ...]:
    """Planned entries and bank rows so alike that most rows fit several."""
    Bills()
    if kind == "transfers":
        _savings()
        kinds = draw.draw(st.lists(TRANSFER_ENTRY, min_size=1, max_size=2))
        sides = st.tuples(st.sampled_from(["checking", "savings"]), st.integers(0, 2))
        return (
            [
                partial(_transfer_entry, *e, policy="wait_for_match", rrule=draw.draw(REPEATS))
                for e in [("transfer", 0, "exact"), *kinds]
            ],
            [
                partial(_side, side, days=days)
                for side, days in draw.draw(st.lists(sides, min_size=1, max_size=3))
            ],
        )
    words = st.sampled_from(["Example Water", "Example Water", "Example Gas"])
    bills = st.tuples(st.just("-45.00"), words, st.integers(0, 1), MODES)
    rows = st.tuples(st.sampled_from(["-45.00", "-45.00", "-50.00"]), words, st.integers(0, 2))
    return (
        [
            partial(_bill, *bill, autopost_policy="wait_for_match", rrule=draw.draw(REPEATS))
            for bill in draw.draw(st.lists(bills, min_size=2, max_size=3))
        ],
        [partial(_bank, *row) for row in draw.draw(st.lists(rows, min_size=1, max_size=3))],
    )


def _edit(schedule_id: uuid.UUID, change: dict[str, Any] | str) -> None:
    """A person's change, made the way the API makes it. A schedule that no
    longer runs has nothing left to change."""
    from purser import schedules

    with _session() as session:
        token = session.scalars(select(ApiToken)).one()
        status = session.get_one(Schedule, schedule_id).status
        if status == "ended" or (status == "paused" and change in ("pause", "restart")):
            return
        if change == "end":
            schedules.end_schedule(session, schedule_id=schedule_id, token=token)
        elif change in ("pause", "restart"):
            schedules.pause_schedule(session, schedule_id=schedule_id, token=token)
            if change == "restart":
                schedules.resume_schedule(session, schedule_id=schedule_id, token=token)
        else:
            fields = {"dtstart": today() + timedelta(days=2)} if change == "move" else change
            assert isinstance(fields, dict)
            schedules.update_schedule(session, schedule_id=schedule_id, token=token, **fields)
        session.commit()


@pytest.mark.parametrize("kind", ["bills", "transfers"])
@SERVICE
@given(data=st.data())
def test_cards_from_before_an_edit_change_nothing_that_matches(
    migrated_engine: Engine, kind: str, data: st.DataObject
) -> None:
    """Under Recommend a pass puts every pair on a card. Then schedules are
    edited, moved, paused or ended, and matching is automatic again. What the
    passes match in the end is what they match with none of those cards:
    which entry a card happened to go to, and that it still holds it,
    decides nothing."""
    reset_db(migrated_engine)
    # An entered occurrence keeps the terms it was entered with.
    entries, rows = _alike(kind, data)
    with _session() as session:
        made = [enter() for enter in entries]
        schedule_ids = [session.get_one(Transaction, entry).schedule_id for entry in made]
    ids = [schedule_id for schedule_id in schedule_ids if schedule_id is not None]
    for arrive in rows:
        arrive()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(appsettings, "matches_on_its_own", lambda: False)
        for _ in range(2):
            with _session() as session:
                waiting = _open_of(session, data.draw(st.permutations(ids)))
            _commit_pass(waiting)
        with _session() as session:
            holders = {session.get_one(Transaction, e).schedule_id for e, _, _ in _live(session)}
        # The first change is to a schedule that holds a card, if one does.
        change = st.one_of(st.sampled_from(EDITS[kind]), st.sampled_from(STOPS))
        first = st.sampled_from([i for i in ids if i in holders] or ids)
        _edit(data.draw(first), data.draw(change))
        if data.draw(st.booleans()):
            _edit(data.draw(st.sampled_from(ids)), data.draw(change))

    def matched(order: list[uuid.UUID], *, cards: bool) -> set[Any]:
        with _session() as session:
            if not cards:
                for card in session.scalars(select(Match).where(Match.state == "proposed")).all():
                    matching._rescind(session, card, reason="test")
            state = _confirmed(_settle(session, _open_of(session, order)))
            session.rollback()
        # Either side of a transfer stands for the whole of it.
        return {expected if kind == "transfers" else (expected, row) for expected, row, _ in state}

    clean = matched(ids, cards=False)
    for order in (ids, ids[::-1]):
        assert matched(order, cards=True) == clean


@pytest.mark.parametrize("holder", [0, 1])
@pytest.mark.parametrize("words", ["elsewhere", "corner shop"])
def test_a_card_gives_way_to_the_bill_whose_criteria_the_row_meets(
    clean_db: None, holder: int, words: str
) -> None:
    """Two bills alike and one payment: a question, on either bill's card.
    Once the second bill names another bank text the payment is the first
    bill's alone, whichever of the two has the card."""
    Bills()
    bills = [_bill("-40.00", "Example Water", autopost_policy="wait_for_match") for _ in range(2)]
    row = _bank("-40.00", "Example Water")
    _card(bills[holder], row, "ambiguous")
    with _session() as session:
        schedule_id = session.get_one(Transaction, bills[1]).schedule_id
    assert schedule_id is not None
    _edit(schedule_id, *_texts(words))
    for _ in range(2):
        _commit_pass(bills)
    with _session() as session:
        assert _live(session) == {(bills[0], row, "confirmed")}


def test_a_returned_card_gives_way_to_nobody(clean_db: None) -> None:
    """A person put it there, so only a person decides it."""
    bills = Bills()
    other, bill = _bill("-40.00", "Corner Shop"), _bill("-40.00", "Example Water")
    row = _bank("-40.00", "Example Water")
    with _session() as session:
        matching.propose_pair(
            session,
            expected=matching._load_tx(session, other),
            posted=matching._load_tx(session, row),
            reason="returned",
            actor_token_id=bills.token_id,
            via="test",
        )
        session.commit()
    for _ in range(2):
        _commit_pass([other, bill])
    with _session() as session:
        assert _live(session) == {(other, row, "proposed")}


@pytest.mark.parametrize("nearest", ["checking", "savings"])
def test_two_rows_on_one_side_of_a_transfer_are_a_question_whichever_row_is_nearest(
    clean_db: None, nearest: str
) -> None:
    """One bank row left Checking and two arrived in Savings. Which of the
    three ranks first says nothing about which arrival is the transfer's."""
    Bills()
    _savings()
    transfer = _transfer_entry("transfer")
    late = 2 if nearest == "savings" else 1
    _side("checking", days=0 if nearest == "checking" else late)
    for days in (late - 1, late) if nearest == "savings" else (late, late):
        _side("savings", days=days)
    for _ in range(3):
        _commit_pass([transfer])
        assert list(_reasons().values()) == ["ambiguous"]
    # Nor does the nightly job, which links transfers after it matches.
    matching.run_matching_job()
    assert list(_reasons().values()) == ["ambiguous"]


def test_a_card_on_one_side_of_a_transfer_leaves_the_question_open(clean_db: None) -> None:
    """The nearest of two arrivals is on another schedule's card, so the row
    that left Checking ranks first of the free ones. It is still a question
    which arrival is the transfer's."""
    Bills()
    _savings()
    transfer, income = _transfer_entry("transfer"), _transfer_entry("in")
    first = _side("savings")
    _side("checking", days=1)
    _side("savings", days=2)
    _card(income, first)
    for _ in range(3):
        _commit_pass([transfer])
        assert {pair[0]: reason for pair, reason in _reasons().items()}[transfer] == "ambiguous"
        with _session() as session:
            assert not _confirmed(_live(session))


@pytest.mark.parametrize("contested", ["checking", "savings"])
def test_a_rival_for_either_side_of_a_transfer_makes_it_a_question(
    clean_db: None, contested: str
) -> None:
    """Another schedule wants the row further from the due date; the nearer
    one, on the other account, is the transfer's alone."""
    Bills()
    _savings()
    transfer = _transfer_entry("transfer")
    _transfer_entry("out" if contested == "checking" else "in")
    _side("checking", days=int(contested == "checking"))
    _side("savings", days=int(contested == "savings"))
    _commit_pass([transfer])
    assert list(_reasons().values()) == ["ambiguous"]


def test_a_transfer_s_two_sides_are_no_question(clean_db: None) -> None:
    Bills()
    _savings()
    transfer = _transfer_entry("transfer")
    sides = {_side("checking", days=1), _side("savings")}
    _commit_pass([transfer])
    with _session() as session:
        ((matched, row, state),) = _live(session)
        assert (matched, state) == (transfer, "confirmed") and row in sides


def test_two_payments_that_both_meet_the_bill_are_a_question_that_stays_one(
    clean_db: None,
) -> None:
    """Two charges from the payee, one on the day and one three days later:
    a card, and pass after pass still only that card."""
    bills = Bills()
    bill = _bill("-40.00", "Example Water", mode="any")
    rows = [_bank("-41.10", "Example Water"), _bank("-38.00", "Example Water", 3)]
    for _ in range(3):
        _commit_pass([bill])
        ((pair, reason),) = _reasons().items()
        assert (pair[0], reason) == (bill, "ambiguous") and pair[1] in rows
    # Told it is not the one on the card, the other has no rival left.
    with _session() as session:
        (match,) = session.scalars(select(Match).where(Match.state == "proposed"))
        matching.reject_match(session, match_id=match.id, token=_token(session, bills.token_id))
        session.commit()
    _commit_pass([bill])
    with _session() as session:
        (left,) = [row for row in rows if row != pair[1]]
        assert _live(session) == {(bill, left, "confirmed")}


def test_a_row_on_another_bill_s_card_is_still_a_rival(clean_db: None) -> None:
    """Two payments meet the water bill, and one of them also meets the water
    works bill, so each bill has a card on one payment. Neither card settles
    the other bill's question on the next pass."""
    Bills()
    water = _bill("-40.00", "Example Water", mode="any")
    works = _bill("-38.00", "Example Water Works")
    near = _bank("-41.10", "Example Water")
    shared = _bank("-38.00", "Example Water Works", 1)
    for _ in range(3):
        _commit_pass([water, works])
        assert _reasons() == {(water, near): "ambiguous", (works, shared): "ambiguous"}


def test_two_bills_of_one_payee_and_one_payment_are_a_question(clean_db: None) -> None:
    """Two "Example Water" bills of one amount three days apart, one payment:
    asked once, and still asked however many passes run."""
    Bills()
    bills = [_bill("-40.00", "Example Water"), _bill("-40.00", "Example Water", 3)]
    row = _bank("-40.00", "Example Water", 1)
    for order in itertools.permutations(bills):
        for _ in range(3):
            _commit_pass(list(order))
            ((pair, reason),) = _reasons().items()
            assert pair[1] == row and reason == "ambiguous"


def test_the_exact_payment_replaces_a_card_on_another_amount(clean_db: None) -> None:
    Bills()
    bill = _bill("-40.00", "Example Water")
    wrong = _bank("-12.00", "Example Water")
    _commit_pass([bill])
    assert _reasons() == {(bill, wrong): "price_changed"}
    right = _bank("-40.00", "Example Water", 3)
    _commit_pass([bill])
    with _session() as session:
        assert _live(session) == {(bill, right, "confirmed")}


# --------------------------------------------------------------------------
# Why a card asks
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "row", "reason"),
    [
        ("exact", ("-40.00", "Example Water", 4), "difference"),
        ("exact", ("-41.00", "Example Water", 0), "price_changed"),
        ("exact", ("-41.00", "Example Water", 5), "price_changed"),
        ("exact", ("-40.00", "CHECK 1042", 2), "payee"),
        ("any", ("-40.00", "CHECK 1042", 2), "payee"),
        # Under ``any`` another amount says nothing, so nothing stands for it.
        ("any", ("-41.00", "CHECK 1042", 0), None),
        ("exact", ("-41.00", "CHECK 1042", 0), None),
        ("exact", ("-40.00", "CHECK 1042", 4), None),
        ("exact", ("-40.00", "Example Water", 6), None),
        # A refund is never the bill.
        ("any", ("40.00", "Example Water", 0), None),
    ],
)
def test_a_card_says_what_does_not_agree(
    clean_db: None, mode: str, row: tuple[str, str, int], reason: str | None
) -> None:
    Bills()
    bill = _bill("-40.00", "Example Water", mode=mode)
    bank = _bank(*row)
    _commit_pass([bill])
    assert _reasons() == ({(bill, bank): reason} if reason else {})


def test_an_occurrence_is_matched_by_its_schedules_payee(clean_db: None) -> None:
    """What a person calls one occurrence does not change what it matches."""
    bills = Bills()
    bill = _bill("-40.00", "Example Water")
    with _session() as session:
        bill = ledger.update_transaction(
            session,
            tx_id=bill,
            token=_token(session, bills.token_id),
            payee_name="Cottage water",
        ).id
        session.commit()
    row = _bank("-40.00", "EXAMPLE WATER 0042")
    _commit_pass([bill])
    with _session() as session:
        assert _live(session) == {(bill, row, "confirmed")}


# --------------------------------------------------------------------------
# An undone match is not made again
# --------------------------------------------------------------------------


def _undo(session: Session, bills: Bills, expected: uuid.UUID) -> uuid.UUID:
    match = session.scalars(
        select(Match).where(Match.expected_id == expected, Match.state == "confirmed")
    ).one()
    clone = matching.unmatch(session, match_id=match.id, token=_token(session, bills.token_id))
    session.commit()
    return clone.id


def _categorize(row: uuid.UUID) -> uuid.UUID:
    """A rule gives the bank row another category: a correction, a new id."""
    with _session() as session:
        head = session.get_one(Transaction, lineage.current_rows(session, [row])[row])
        target = ledger.ensure_category_path(
            session, f"{OTHER}.c{uuid.uuid4().hex[:6]}", actor_token_id=None
        )
        out = categorize._apply_category(
            session,
            head,
            target.id,
            provenance={"source": "rule"},
            actor_token_id=None,
            token=None,
        ).id
        session.commit()
        return out


def _post(row: uuid.UUID, amount: str, payee: str) -> uuid.UUID:
    """The bank posts the pending row as a new one, which carries it on."""
    posted = _bank(amount, payee)
    with _session() as session:
        head = lineage.current_rows(session, [row])[row]
        reconcile.void_pending(
            session,
            session.get_one(Transaction, head),
            successor=session.get_one(Transaction, posted),
            account_id=session.scalars(select(Account.id).where(Account.path == CHECKING)).one(),
        )
        session.commit()
    return posted


def _pending(amount: str, payee: str) -> uuid.UUID:
    from purser.core import ledger as core

    with _session() as session:
        tx = ledger.create_flat_transaction(
            session,
            account_ref=CHECKING,
            category_ref=BILLS,
            amount=Decimal(amount),
            date=today(),
            payee_name=payee,
            requested_status=core.Status.PENDING,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"decision-{uuid.uuid4().hex}",
        )
        session.commit()
        return tx.id


def _line_is_free(row: uuid.UUID, expected: uuid.UUID) -> None:
    """No live match holds the bank line, and passes leave it so."""
    for _ in range(2):
        _commit_pass([expected])
        with _session() as session:
            assert _live(session) == set()
            assert not matching._live_matches_on_lineage(
                session, [session.get_one(Transaction, lineage.current_rows(session, [row])[row])]
            )


def test_an_undone_match_on_a_pending_row_stays_undone_once_it_posts_and_is_categorized(
    clean_db: None,
) -> None:
    """The bill matched the pending row; undone; the row posts, and a rule
    categorizes the posted row (a new id). It is the same payment still."""
    bills = Bills()
    bill = _bill("-40.00", "Example Water")
    pending = _pending("-40.00", "Example Water")
    _commit_pass([bill])
    with _session() as session:
        assert _live(session) == {(bill, pending, "confirmed")}
        reopened = _undo(session, bills, bill)
    posted = _post(pending, "-40.00", "Example Water")
    _categorize(posted)
    _line_is_free(pending, reopened)
    # Another payment still settles it.
    other = _bank("-40.00", "Example Water", 1)
    _commit_pass([reopened])
    with _session() as session:
        assert _live(session) == {(reopened, other, "confirmed")}


@SERVICE
@given(
    before=st.integers(0, 2),
    after=st.lists(st.sampled_from(["categorize", "post"]), max_size=4),
    by_card=st.booleans(),
)
def test_an_undone_pair_never_comes_back(
    migrated_engine: Engine, before: int, after: list[str], by_card: bool
) -> None:
    """However often the row is corrected before and after, wherever among
    those it posts, and whether the match was undone or its card rejected."""
    reset_db(migrated_engine)
    bills = Bills()
    bill = _bill("-40.00", "Example Water")
    row = _pending("-40.00", "Example Water")
    for _ in range(before):
        _categorize(row)
    with _session() as session:
        head = lineage.current_rows(session, [row])[row]
    if by_card:
        match_id = _card(bill, head)
        with _session() as session:
            matching.reject_match(session, match_id=match_id, token=_token(session, bills.token_id))
            session.commit()
        reopened = bill
    else:
        _commit_pass([bill])
        with _session() as session:
            assert _live(session) == {(bill, head, "confirmed")}
            reopened = _undo(session, bills, bill)
    _line_is_free(row, reopened)
    posted = False
    for step in after:
        if step == "categorize":
            _categorize(row)
        elif not posted:
            posted = True
            _post(row, "-40.00", "Example Water")
        _line_is_free(row, reopened)


def test_a_vanished_pending_undoes_nothing(clean_db: None) -> None:
    """The bank dropped a pending row the bill had matched: the bill opens
    again, nobody said no to anything, and the payment that posts settles it."""
    Bills()
    bill = _bill("-40.00", "Example Water")
    pending = _pending("-40.00", "Example Water")
    _commit_pass([bill])
    with _session() as session:
        reconcile.void_pending(session, session.get_one(Transaction, pending), successor=None)
        session.commit()
        opened = [
            tx.id
            for tx in session.scalars(
                select(Transaction).where(
                    Transaction.schedule_id.is_not(None), due_entries.open_clause()
                )
            )
        ]
    row = _bank("-40.00", "Example Water")
    _commit_pass(opened)
    with _session() as session:
        assert {(p, s) for _, p, s in _live(session)} == {(row, "confirmed")}


# --------------------------------------------------------------------------
# A one-off entry keeps its own rule
# --------------------------------------------------------------------------


def test_a_manual_transactions_card_is_not_withdrawn_by_the_criteria(
    admin_client: TestClient,
) -> None:
    """The withdrawal is for a schedule's occurrences: a card on a manual
    transaction stays until a person answers it."""
    from tests.test_entry_matching import _entry, _feed, _run, _seed
    from tests.test_entry_matching import _live as _entry_card

    _seed(admin_client)
    entry = _entry(admin_client, amount="-40.00", payee="Garden Shop")
    row = _feed(amount="-55.00", payee="CORNER MARKET")
    _card(uuid.UUID(entry), uuid.UUID(row))
    _run(admin_client)
    card = _entry_card(entry)
    assert card is not None and card["posted_id"] == row
