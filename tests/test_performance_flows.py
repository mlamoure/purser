"""The value and external-flow series of investment accounts (issue #1344,
decisions 342 and 343), on synthetic ledgers.

Prices are held constant in these tests, so every change in value is money
in or out, income, fees or nothing: the market gain of every day must be 0.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from purser import crypto, ledger
from purser.core import ledger as core_ledger
from purser.core import performance as perf
from purser.feed import movements as feed_movements
from purser.holdings import prices, service
from purser.investments import series as inv
from purser.models import Account, HoldingsSnapshot, RawFetch, ShareMovement
from tests.conftest import today

D = Decimal
POSTED = core_ledger.Status.POSTED


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _ago(n: int) -> date:
    return today() - timedelta(days=n)


def _account(
    session: Session, name: str, type_: str = "brokerage", *, manual: bool = True
) -> Account:
    account = ledger.create_account(
        session,
        name=name,
        type_=type_,
        path=f"assets.{name.lower()}_{uuid.uuid4().hex[:6]}",
        actor_token_id=None,
    )
    if type_ == "brokerage" and manual:
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
    session.flush()
    return account


def _category(session: Session, path: str) -> str:
    return str(ledger.ensure_category_path(session, path, actor_token_id=None).id)


def _flat(session: Session, account: Account, path: str, amount: str, on: date) -> None:
    ledger.create_flat_transaction(
        session,
        account_ref=str(account.id),
        category_ref=_category(session, path),
        amount=D(amount),
        date=on,
        requested_status=POSTED,
        token=None,
    )


def _transfer(session: Session, source: Account, target: Account, amount: str, on: date) -> None:
    ledger.create_transfer(
        session,
        from_account_ref=str(source.id),
        to_account_ref=str(target.id),
        amount=D(amount),
        date=on,
        requested_status=POSTED,
        token=None,
    )


def _close(session: Session, symbol: str, close: str, on: date) -> None:
    prices.record_price(session, symbol=symbol, price_date=on, close=D(close), token=None)


def _position(
    session: Session, account: Account, symbol: str, quantity: str, on: date
) -> uuid.UUID:
    recorded = service.record_position(
        session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=D(quantity),
        as_of=on,
        token=None,
    )
    return recorded.position.id


def _event(
    session: Session, position_id: uuid.UUID, kind: str, quantity: str, on: date, **extra: object
) -> None:
    service.record_event(
        session,
        position_id=position_id,
        kind=kind,
        occurred_on=on,
        quantity=D(quantity),
        token=None,
        **extra,  # type: ignore[arg-type]
    )


def _scope(
    session: Session, accounts: list[Account], start: date, end: date | None = None
) -> inv.ScopeSeries:
    session.commit()  # the running balances are written at commit
    return inv.scope_series(session, accounts, start, end or today())


def _by_day(s: perf.Series) -> dict[date, perf.Day]:
    return {d.on: d for d in s.days}


def _market_gain_every_day(s: perf.Series) -> list[tuple[date, Decimal]]:
    out = []
    for before, day in zip(s.days, s.days[1:], strict=False):
        market = day.value - before.value - day.added - day.joined - day.income - day.fees
        if market != 0:
            out.append((day.on, market))
    return out


@pytest.fixture
def session(clean_db: None, db_session: Session) -> Session:
    return db_session


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "virtual", "expected"),
    [
        ("assets.checking", False, "added"),
        ("income.dividends", True, "income"),
        ("income.interest.savings", True, "income"),
        ("income.capital_gains", True, "income"),
        ("income.other", True, "income"),
        ("income.salary", True, "added"),
        ("income.employer_contributions", True, "added"),
        ("income.gifts", True, "added"),
        ("income.retirement", True, "added"),
        ("income.uncategorized", True, "uncategorized"),
        ("expenses.uncategorized", True, "uncategorized"),
        ("expenses.fees", True, "fees"),
        ("expenses.fees.other", True, "fees"),
        ("expenses.services.financial", True, "added"),
        ("expenses.food.groceries", True, "added"),
        ("expenses.reconciliation_adjustments", True, "inside"),
        ("equity.securities", True, "inside"),
        ("equity.opening_balances", True, "joined"),
        ("equity.split_clearing", True, "added"),
    ],
)
def test_classify(path: str, virtual: bool, expected: str) -> None:
    assert inv.classify(path, is_virtual=virtual) == expected


# ---------------------------------------------------------------------------
# Cash
# ---------------------------------------------------------------------------


def test_a_transfer_counts_at_account_scope_and_nets_out_between_two(session: Session) -> None:
    checking = _account(session, "Checking", "checking")
    a, b = _account(session, "A"), _account(session, "B")
    _flat(session, checking, "income.salary", "5000", _ago(40))
    _transfer(session, checking, a, "1000", _ago(30))
    _transfer(session, a, b, "400", _ago(20))
    start = _ago(25)
    one = _by_day(_scope(session, [a], start).series)
    assert one[_ago(20)].added == D(-400)
    both = _scope(session, [a, b], start)
    days = _by_day(both.series)
    assert days[_ago(20)].added == 0  # between two accounts of the scope
    assert days[_ago(20)].value == D(1000)
    assert _market_gain_every_day(both.series) == []


def test_income_fees_and_money_from_outside(session: Session) -> None:
    broker = _account(session, "Broker")
    _flat(session, broker, "income.salary", "1000", _ago(30))
    start = _ago(20)
    _flat(session, broker, "income.dividends", "40", _ago(10))
    _flat(session, broker, "income.capital_gains", "25", _ago(9))  # a distribution: return
    _flat(session, broker, "income.employer_contributions", "300", _ago(8))  # money in
    _flat(session, broker, "expenses.fees", "-5", _ago(7))
    _flat(session, broker, "expenses.food.groceries", "-60", _ago(6))  # spent from the account
    scope = _scope(session, [broker], start)
    fig = perf.figures(scope.series)
    assert (fig.income, fig.fees, fig.added) == (D("65.0000"), D("-5.0000"), D("240.0000"))
    assert fig.market_gain == 0


def test_a_split_row_gives_each_line_its_class(session: Session) -> None:
    broker = _account(session, "Broker")
    _flat(session, broker, "income.salary", "1000", _ago(30))
    lines = [
        core_ledger.SplitLine(
            category_id=uuid.UUID(_category(session, "income.dividends")), amount=D(100)
        ),
        core_ledger.SplitLine(
            category_id=uuid.UUID(_category(session, "expenses.fees")), amount=D(-5)
        ),
    ]
    ledger.create_split_transaction(
        session,
        account_ref=str(broker.id),
        amount=D(95),
        lines=lines,
        date=_ago(5),
        requested_status=POSTED,
        token=None,
    )
    day = _by_day(_scope(session, [broker], _ago(10)).series)[_ago(5)]
    assert (day.income, day.fees, day.added) == (D(100), D(-5), D(0))


def test_uncategorized_rows_are_return_and_reported_in_and_out(session: Session) -> None:
    broker = _account(session, "Broker")
    _flat(session, broker, "income.salary", "1000", _ago(30))
    _flat(session, broker, "income.uncategorized", "200", _ago(5))
    _flat(session, broker, "expenses.uncategorized", "-50", _ago(4))
    scope = _scope(session, [broker], _ago(10))
    fig = perf.figures(scope.series)
    assert fig.added == 0 and fig.market_gain == D("150.0000")
    assert (scope.uncategorized_in, scope.uncategorized_out, scope.uncategorized_rows) == (
        D(200),
        D(-50),
        2,
    )


# ---------------------------------------------------------------------------
# Shares without cash
# ---------------------------------------------------------------------------


def test_a_vest_and_a_recount_are_money_added_not_gain(session: Session) -> None:
    broker = _account(session, "Broker")
    _close(session, "QVEST", "50", _ago(90))
    position = _position(session, broker, "QVEST", "10", _ago(60))
    _event(
        session,
        position,
        "vest",
        "4",
        _ago(10),
        price=D(50),
        gross_quantity=D(6),
        withheld_quantity=D(2),
    )
    service.record_position(
        session,
        account_ref=str(broker.id),
        symbol="QVEST",
        quantity=D(20),
        as_of=_ago(5),
        token=None,
    )
    scope = _scope(session, [broker], _ago(20))
    days = _by_day(scope.series)
    assert days[_ago(10)].added == D(200)  # 4 net shares at 50
    assert days[_ago(5)].added == D(300)  # 14 -> 20 shares
    assert _market_gain_every_day(scope.series) == []


def test_shares_moved_with_no_cash_both_ways(session: Session) -> None:
    broker = _account(session, "Broker")
    _close(session, "QMOVE", "20", _ago(90))
    position = _position(session, broker, "QMOVE", "100", _ago(60))
    _event(session, position, "buy", "10", _ago(12), price=D(20), funded_from="none")
    _event(session, position, "sell", "5", _ago(9), price=D(20), proceeds_to="none")
    _event(session, position, "transfer_out", "15", _ago(6))
    scope = _scope(session, [broker], _ago(20))
    days = _by_day(scope.series)
    assert (days[_ago(12)].added, days[_ago(9)].added, days[_ago(6)].added) == (
        D(200),
        D(-100),
        D(-300),
    )
    assert _market_gain_every_day(scope.series) == []


def test_a_buy_from_the_accounts_cash_is_inside(session: Session) -> None:
    broker = _account(session, "Broker")
    _close(session, "QCASH", "10", _ago(90))
    _flat(session, broker, "income.salary", "5000", _ago(60))
    position = _position(session, broker, "QCASH", "0", _ago(59))
    _event(session, position, "buy", "30", _ago(10), price=D(10), funded_from="cash")
    scope = _scope(session, [broker], _ago(20))
    fig = perf.figures(scope.series)
    assert fig.added == 0 and fig.market_gain == 0


def test_a_recount_after_the_feed_counts_only_its_change(session: Session) -> None:
    """B2: a feed account switched to hand tracking; the first recount is
    measured against the feed's count, not against nothing."""
    broker = _account(session, "Plan", manual=False)
    _close(session, "QFEED", "10", _ago(90))
    for n in range(40, 19, -1):
        session.add(
            HoldingsSnapshot(
                account_id=broker.id,
                as_of=_ago(n),
                symbol="QFEED",
                quantity=D(100),
                market_value=D(1000),
                source="feed",
            )
        )
    session.flush()
    ledger.update_account(
        session, account_id=broker.id, holdings_source="manual", actor_token_id=None
    )
    service.record_position(
        session,
        account_ref=str(broker.id),
        symbol="QFEED",
        quantity=D(110),
        as_of=_ago(15),
        token=None,
    )
    days = _by_day(_scope(session, [broker], _ago(30)).series)
    assert days[_ago(15)].added == D(100)  # 10 shares at 10, not 110


def test_a_backdated_event_in_a_feed_period_is_no_flow(session: Session) -> None:
    broker = _account(session, "Plan", manual=False)
    _close(session, "QBACK", "10", _ago(90))
    for n in range(40, 19, -1):
        session.add(
            HoldingsSnapshot(
                account_id=broker.id,
                as_of=_ago(n),
                symbol="QBACK",
                quantity=D(100),
                market_value=D(1000),
                source="feed",
            )
        )
    session.flush()
    ledger.update_account(
        session, account_id=broker.id, holdings_source="manual", actor_token_id=None
    )
    position = _position(session, broker, "QBACK", "100", _ago(15))
    # Dated inside the feed's days: the feed's set is the value there.
    _event(
        session,
        position,
        "vest",
        "5",
        _ago(30),
        price=D(10),
        gross_quantity=D(5),
        withheld_quantity=D(0),
    )
    scope = _scope(session, [broker], _ago(35))
    days = _by_day(scope.series)
    assert days[_ago(30)].added == 0


# ---------------------------------------------------------------------------
# Joining and leaving
# ---------------------------------------------------------------------------


def test_an_account_joins_on_its_first_value_and_a_rollover_stays_money_added(
    session: Session,
) -> None:
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "9000", _ago(60))
    ira = _account(session, "IRA")
    _transfer(session, checking, ira, "5000", _ago(10))  # opens it: a rollover
    scope = _scope(session, [ira], _ago(20))
    days = _by_day(scope.series)
    assert days[_ago(10)].added == D(5000)
    assert days[_ago(10)].joined == 0
    assert scope.first_value_day == _ago(10)


def test_a_feed_account_joins_on_its_first_set_with_its_cash_history_inside(
    session: Session,
) -> None:
    plan = _account(session, "Plan", manual=False)
    _flat(session, plan, "income.uncategorized", "300", _ago(30))  # cash before holdings
    session.add(
        HoldingsSnapshot(
            account_id=plan.id,
            as_of=_ago(10),
            symbol="QPLAN",
            quantity=D(5),
            market_value=D(700),
            source="feed",
        )
    )
    scope = _scope(session, [plan], _ago(40))
    days = _by_day(scope.series)
    assert days[_ago(11)].value == 0  # holdings unknown before the first set
    assert days[_ago(10)].joined == D(1000)
    assert perf.figures(scope.series).gain == 0


def test_share_events_on_the_start_day_are_part_of_the_joining(session: Session) -> None:
    broker = _account(session, "Broker")
    _close(session, "QSTART", "10", _ago(90))
    position = _position(session, broker, "QSTART", "10", _ago(10))
    _event(
        session,
        position,
        "vest",
        "5",
        _ago(10),
        price=D(10),
        gross_quantity=D(5),
        withheld_quantity=D(0),
    )
    day = _by_day(_scope(session, [broker], _ago(20)).series)[_ago(10)]
    assert (day.joined, day.added) == (D(150), D(0))


def test_a_closed_account_leaves_on_its_close_date(session: Session) -> None:
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "9000", _ago(60))
    broker = _account(session, "Broker")
    _transfer(session, checking, broker, "2000", _ago(50))
    ledger.close_account(
        session,
        account_id=broker.id,
        adjustment_category="expenses.reconciliation_adjustments",
        token=None,
    )
    scope = _scope(session, [broker], _ago(55))
    days = _by_day(scope.series)
    assert days[today()].joined == D(-2000)
    assert days[today()].value == 0
    assert _market_gain_every_day(scope.series) == []


# ---------------------------------------------------------------------------
# Plaid's share movements
# ---------------------------------------------------------------------------


def test_a_plaid_transfer_in_counts_on_the_first_set_that_shows_it(session: Session) -> None:
    plan = _account(session, "Plan", manual=False)
    for n, quantity in ((20, 10), (12, 10), (8, 14)):
        session.add(
            HoldingsSnapshot(
                account_id=plan.id,
                as_of=_ago(n),
                symbol="QIN",
                quantity=D(quantity),
                market_value=D(quantity * 50),
                source="feed",
            )
        )
    fetch = RawFetch(content_hash=uuid.uuid4().hex, payload_enc=crypto.encrypt("{}"), source="csv")
    session.add(fetch)
    session.flush()
    session.add(
        ShareMovement(
            account_id=plan.id,
            kind="transfer_in",
            occurred_on=_ago(10),  # before the set that shows it
            posted_on=_ago(10),
            symbol="QIN",
            quantity=D(4),
            cash_identity=uuid.uuid4().hex,
            source="plaid",
            identity_hash=feed_movements.identity(uuid.uuid4().hex),
            raw_fetch_id=fetch.id,
        )
    )
    scope = _scope(session, [plan], _ago(15))
    days = _by_day(scope.series)
    assert days[_ago(8)].added == D(200)  # 4 shares at the set's 50
    assert days[_ago(10)].added == 0
    assert _market_gain_every_day(scope.series) == []


def _plaid_movement(
    session: Session, account: Account, kind: str, symbol: str, quantity: str, on: date
) -> None:
    fetch = RawFetch(content_hash=uuid.uuid4().hex, payload_enc=crypto.encrypt("{}"), source="csv")
    session.add(fetch)
    session.flush()
    session.add(
        ShareMovement(
            account_id=account.id,
            kind=kind,
            occurred_on=on,
            posted_on=on,
            symbol=symbol,
            quantity=D(quantity),
            cash_identity=uuid.uuid4().hex,
            source="plaid",
            identity_hash=feed_movements.identity(uuid.uuid4().hex),
            raw_fetch_id=fetch.id,
        )
    )


def _feed_set(session: Session, account: Account, n: int, **held: int) -> None:
    for symbol, quantity in held.items():
        session.add(
            HoldingsSnapshot(
                account_id=account.id,
                as_of=_ago(n),
                symbol=symbol,
                quantity=D(quantity),
                market_value=D(quantity * 50),
                source="feed",
            )
        )


def test_a_plaid_transfer_out_of_a_whole_position_counts_on_the_first_set_without_it(
    session: Session,
) -> None:
    """Review B1: the feed writes no zero row when a symbol leaves."""
    plan = _account(session, "Plan", manual=False)
    _feed_set(session, plan, 20, QOUT=10, QKEEP=4)
    _feed_set(session, plan, 12, QOUT=10, QKEEP=4)
    _feed_set(session, plan, 8, QKEEP=4)  # QOUT is gone
    _plaid_movement(session, plan, "transfer_out", "QOUT", "-10", _ago(10))
    scope = _scope(session, [plan], _ago(15))
    days = _by_day(scope.series)
    assert days[_ago(8)].added == D(-500)  # 10 shares at the last set's 50
    assert _market_gain_every_day(scope.series) == []


def test_a_plaid_movement_waits_for_the_set_whose_count_changed(session: Session) -> None:
    """Review B2: a set the bank sent on the movement's day may still show
    the old count."""
    plan = _account(session, "Plan", manual=False)
    _feed_set(session, plan, 12, QLAG=10)
    _feed_set(session, plan, 10, QLAG=10)  # the movement's day, old count
    _feed_set(session, plan, 9, QLAG=14)
    _plaid_movement(session, plan, "transfer_in", "QLAG", "4", _ago(10))
    scope = _scope(session, [plan], _ago(15))
    days = _by_day(scope.series)
    assert (days[_ago(10)].added, days[_ago(9)].added) == (D(0), D(200))
    assert _market_gain_every_day(scope.series) == []


def test_a_last_transfer_out_on_the_close_day_stays_money_out(session: Session) -> None:
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "9000", _ago(60))
    broker = _account(session, "Broker")
    _transfer(session, checking, broker, "2000", _ago(50))
    _transfer(session, broker, checking, "2000", today())
    session.commit()
    ledger.close_account(session, account_id=broker.id, adjustment_category=None, token=None)
    scope = _scope(session, [broker], _ago(55))
    day = _by_day(scope.series)[today()]
    assert (day.added, day.joined, day.value) == (D(-2000), D(0), D(0))
    assert _market_gain_every_day(scope.series) == []


# ---------------------------------------------------------------------------
# The values are net worth's
# ---------------------------------------------------------------------------


def test_values_equal_net_worths_breakdown(session: Session) -> None:
    from purser import networth

    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "9000", _ago(60))
    broker = _account(session, "Broker")
    _close(session, "QNW", "12.5", _ago(90))
    _transfer(session, checking, broker, "3000", _ago(45))
    position = _position(session, broker, "QNW", "0", _ago(44))
    _event(session, position, "buy", "100", _ago(30), price=D("12.5"), funded_from="cash")
    _flat(session, broker, "income.dividends", "18", _ago(20))
    session.flush()
    start = _ago(40)
    scope = _scope(session, [broker], start)
    worth = networth.net_worth_on(session, [d.on for d in scope.series.days])
    for day in scope.series.days:
        listed = [b["value"] for b in worth[day.on]["breakdown"] if b["account_id"] == broker.id]
        assert day.value == (listed[0] if listed else 0), day.on


def test_the_read_issues_the_same_statements_whatever_the_length(session: Session) -> None:
    from sqlalchemy import event

    broker = _account(session, "Broker")
    _close(session, "QLEN", "10", _ago(400))
    _position(session, broker, "QLEN", "5", _ago(380))
    _flat(session, broker, "income.dividends", "3", _ago(100))
    session.flush()
    session.commit()
    counts = []
    seen = [0]

    def count(*_args: object) -> None:
        seen[0] += 1

    engine = session.get_bind()
    for days in (30, 360):
        seen[0] = 0
        event.listen(engine, "before_cursor_execute", count)
        try:
            inv.scope_series(session, [broker], _ago(days), today())
        finally:
            event.remove(engine, "before_cursor_execute", count)
        counts.append(seen[0])
    assert counts[0] == counts[1], counts


# ---------------------------------------------------------------------------
# The property: at constant prices nothing is market gain
# ---------------------------------------------------------------------------

from hypothesis import HealthCheck, example, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from purser.ledger import LedgerError  # noqa: E402

OUTSIDE = ["income.salary", "income.employer_contributions", "income.gifts", "income.retirement"]
SPLIT_AGO = 25  # QPA splits 2:1 then; its close goes from 10 to 5
OPS = st.lists(
    st.tuples(
        st.sampled_from(
            [
                "transfer_in",
                "transfer_out",
                "between",
                "contribution",
                "withdrawal",
                "vest",
                "buy_outside",
                "sell_away",
                "transfer_shares_out",
                "recount",
                "buy_cash",
                "sell_cash",
                "dividend",
                "fee",
                "join",
                "plaid_in",
                "plaid_out",
            ]
        ),
        st.integers(min_value=1, max_value=40),  # days ago
        st.integers(min_value=0, max_value=2),  # which account
        st.integers(min_value=1, max_value=20),  # how many
    ),
    min_size=5,
    max_size=25,
)


def _price(symbol: str, on: date) -> Decimal:
    if symbol == "QPA" and on >= _ago(SPLIT_AGO):
        return D(5)
    return D(10)


@settings(
    max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(ops=OPS, backdate=st.booleans(), lag=st.booleans())
# Out and back in a day apart, the set a day late: the set before the
# second movement shows its count, which is not yet the second's.
@example(
    ops=[
        ("transfer_in", 1, 0, 1),
        ("transfer_in", 1, 0, 1),
        ("transfer_in", 1, 0, 1),
        ("plaid_in", 1, 0, 1),
        ("plaid_out", 2, 0, 1),
    ],
    backdate=False,
    lag=True,
)
def test_at_constant_prices_no_day_has_a_market_gain(
    clean_db: None,
    db_session: Session,
    ops: list[tuple[str, int, int, int]],
    backdate: bool,
    lag: bool,
) -> None:
    """Every flow kind on random days, across five accounts: two tracked by
    hand (one with a 2:1 split, its close halving that day), one switched
    from a feed to hand tracking with events backdated into its feed days,
    one on a feed with Plaid share movements in and out (whole positions
    included, a set possibly lagging a day behind), and one closed after a
    last transfer out. With every close constant (save the split's), the
    market gain of every day is 0 at the scope of each account, of pairs,
    and of all."""
    session = db_session
    from tests.conftest import reset_db

    session.rollback()  # the last example's reads end before the reset
    reset_db(session.get_bind())
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "100000", _ago(80))
    symbols = ["QPA", "QPB", "QPC"]
    for symbol in symbols:
        _close(session, symbol, "10", _ago(90))
    _close(session, "QPA", "5", _ago(SPLIT_AGO))
    a, b = _account(session, "A"), _account(session, "B")
    feed = _account(session, "C", manual=False)
    for n in range(70, 49, -1):
        session.add(
            HoldingsSnapshot(
                account_id=feed.id,
                as_of=_ago(n),
                symbol="QPC",
                quantity=D(50),
                market_value=D(500),
                source="feed",
            )
        )
    session.flush()
    ledger.update_account(
        session, account_id=feed.id, holdings_source="manual", actor_token_id=None
    )
    plaid = _account(session, "D", manual=False)
    closing = _account(session, "E")
    accounts = [a, b, feed]
    _transfer(session, checking, a, "5000", _ago(60))
    _transfer(session, checking, closing, "700", _ago(30))
    positions = {
        a.id: _position(session, a, "QPA", "100", _ago(60)),
        b.id: None,
        feed.id: _position(session, feed, "QPC", "50", _ago(45)),
    }
    service.record_split(
        session,
        position_id=positions[a.id],
        occurred_on=_ago(SPLIT_AGO),
        numerator=2,
        denominator=1,
        token=None,
    )
    if backdate:
        assert positions[feed.id] is not None
        try:
            with session.begin_nested():
                _event(
                    session,
                    positions[feed.id],
                    "vest",
                    "3",
                    _ago(55),
                    price=D(10),
                    gross_quantity=D(3),
                    withheld_quantity=D(0),
                )
        except LedgerError:
            pass
    plaid_moves: list[tuple[int, int]] = []  # (days ago, signed shares)
    for kind, days_ago, which, n in ops:
        account = accounts[which]
        other = accounts[(which + 1) % 3]
        on = _ago(days_ago)
        amount = str(n * 10)
        if kind in ("plaid_in", "plaid_out"):
            plaid_moves.append((days_ago, n if kind == "plaid_in" else -n))
            continue
        try:
            with session.begin_nested():
                if kind == "join" and positions[b.id] is None:
                    _transfer(session, checking, b, "1000", on)
                    positions[b.id] = _position(session, b, "QPB", str(n), on)
                elif kind == "transfer_in":
                    _transfer(session, checking, account, amount, on)
                elif kind == "transfer_out":
                    _transfer(session, account, checking, amount, on)
                elif kind == "between":
                    _transfer(session, account, other, amount, on)
                elif kind == "contribution":
                    _flat(session, account, OUTSIDE[n % 4], amount, on)
                elif kind == "withdrawal":
                    _flat(session, account, "expenses.food.groceries", f"-{amount}", on)
                elif kind == "dividend":
                    _flat(session, account, "income.dividends", amount, on)
                elif kind == "fee":
                    _flat(session, account, "expenses.fees", f"-{n}", on)
                elif positions[account.id] is not None:
                    position = positions[account.id]
                    assert position is not None
                    price = _price(symbols[which], on)
                    if kind == "vest":
                        _event(
                            session,
                            position,
                            "vest",
                            str(n),
                            on,
                            price=price,
                            gross_quantity=D(n),
                            withheld_quantity=D(0),
                        )
                    elif kind == "buy_outside":
                        _event(
                            session, position, "buy", str(n), on, price=price, funded_from="none"
                        )
                    elif kind == "sell_away":
                        _event(
                            session, position, "sell", str(n), on, price=price, proceeds_to="none"
                        )
                    elif kind == "transfer_shares_out":
                        _event(session, position, "transfer_out", str(n), on)
                    elif kind == "recount":
                        service.record_position(
                            session,
                            account_ref=str(account.id),
                            symbol=symbols[which],
                            quantity=D(n * 5),
                            as_of=on,
                            token=None,
                        )
                    elif kind == "buy_cash":
                        _event(
                            session,
                            position,
                            "buy",
                            str(n),
                            on,
                            price=price,
                            funded_from="cash",
                            force_cash=True,
                        )
                    elif kind == "sell_cash":
                        _event(
                            session,
                            position,
                            "sell",
                            str(n),
                            on,
                            price=price,
                            proceeds_to="cash",
                            force_cash=True,
                        )
        except LedgerError:
            continue  # refused (an oversell, a date before the position): no row
    # The Plaid account: a set every day; QDA starts at 20 shares and moves
    # as Plaid says (never below 0), its set reflecting it that day or, with
    # ``lag``, a day later; QKEEP keeps the sets present when QDA is gone.
    count = 20
    by_day: dict[int, int] = {}
    for days_ago, shares in sorted(plaid_moves, reverse=True):
        shares = max(shares, -count)
        if shares == 0:
            continue
        count += shares
        _plaid_movement(
            session,
            plaid,
            "transfer_in" if shares > 0 else "transfer_out",
            "QDA",
            str(shares),
            _ago(days_ago),
        )
        shown = max(days_ago - (1 if lag else 0), 0)
        by_day[shown] = count
    held = 20
    for n in range(60, -1, -1):
        held = by_day.get(n, held)
        _feed_set(session, plaid, n, QKEEP=5, **({"QDA": held} if held else {}))
    session.flush()
    _transfer(session, closing, checking, "700", today())
    session.commit()
    ledger.close_account(session, account_id=closing.id, adjustment_category=None, token=None)
    start = _ago(65)
    everyone = [a, b, feed, plaid, closing]
    scopes = [[a], [b], [feed], [plaid], [closing], [a, b], [a, feed, plaid], everyone]
    for scope in scopes:
        found = _scope(session, scope, start)
        assert _market_gain_every_day(found.series) == [], [x.name for x in scope]
