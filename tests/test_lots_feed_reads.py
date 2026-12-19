"""Lots on an account whose holdings come from the feed: the reads (#1324,
decisions 364 and 365; plan-1324 PR A2).

The feed stays the count and value. A feed line takes its cost from its
lots when they hold every share the feed reports, else the feed's, and says
which; shares beyond the lots are not in a lot, lots beyond the feed are
shown as such; a vest on the feed is money added. Synthetic data only."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from purser import db
from purser.holdings import awards, captures, lots, portfolio, service, summary
from purser.models import Account, HoldingsSnapshot
from tests.conftest import now, today
from tests.test_lots_feed import D, _account, _capture, _lot, _symbol


def _set(
    session: Session, account: Account, on: date, rows: dict[str, tuple[str, str | None]]
) -> None:
    """One feed set: symbol as sent -> (shares, the feed's total cost);
    worth 10 a share."""
    for symbol, (quantity, cost) in rows.items():
        session.add(
            HoldingsSnapshot(
                account_id=account.id,
                as_of=on,
                symbol=symbol,
                quantity=Decimal(quantity),
                market_value=Decimal(quantity) * 10,
                cost_basis=Decimal(cost) if cost is not None else None,
            )
        )
    session.flush()


def _line(session: Session, account: Account, symbol: str) -> summary.SummaryLine:
    found = summary.summarize(session, account)
    [line] = [line for line in found.lines if line.symbol.strip().upper() == symbol]
    return line


def _lot_summary(session: Session, account: Account, symbol: str) -> lots.LotSummary:
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return lots.summary(session, position)


class TestCost:
    def test_lots_holding_every_share_give_the_cost_else_the_feed(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _set(db_session, account, today() - 10 * D, {symbol: ("100", "700")})
        before = _line(db_session, account, symbol)
        assert before.cost_basis == Decimal(700) and before.cost_source == "feed"
        assert before.position_id is None and before.open_lots is None
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 9 * D
        )
        line = _line(db_session, account, symbol)
        assert line.cost_basis == Decimal(800) and line.cost_source == "lots"
        assert line.position_id is not None and line.open_lots == 1
        assert line.unrealized_gain == Decimal(200)
        # A reinvestment the lots do not hold yet: the feed's cost.
        _set(db_session, account, today() - 3 * D, {symbol: ("104", "734")})
        line = _line(db_session, account, symbol)
        assert line.cost_basis == Decimal(734) and line.cost_source == "feed"
        held = _lot_summary(db_session, account, symbol)
        assert held.count_source == "feed" and held.quantity == Decimal(104)
        assert held.unallocated == Decimal(4) and held.over_count == 0

    def test_lots_beyond_the_feed_are_shown_and_never_a_sale(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _set(db_session, account, today() - 10 * D, {symbol: ("100", "700")})
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 9 * D
        )
        _set(db_session, account, today() - 2 * D, {symbol: ("70", "490")})
        held = _lot_summary(db_session, account, symbol)
        assert held.over_count == Decimal(30) and held.unallocated == 0
        assert held.cost_basis is None
        line = _line(db_session, account, symbol)
        assert line.cost_basis == Decimal(490) and line.cost_source == "feed"

    def test_two_spellings_of_one_ticker_are_one_line(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _set(
            db_session,
            account,
            today() - 10 * D,
            {symbol: ("60", "420"), f" {symbol.lower()}": ("40", "280")},
        )
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 9 * D
        )
        found = summary.summarize(db_session, account)
        [line] = found.lines
        assert line.quantity == Decimal(100) and line.market_value == Decimal(1000)
        assert line.cost_basis == Decimal(800) and line.cost_source == "lots"


class TestPositionsAndTerms:
    def test_a_feed_position_reads_the_feed(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _set(db_session, account, today() - 10 * D, {symbol: ("100", "700")})
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 9 * D
        )
        [state] = service.position_states(db_session, account, stale_days=7)
        assert state.count_source == "feed" and state.quantity == Decimal(100)
        assert state.market_value == Decimal(1000) and state.price is not None
        assert state.price.close == Decimal(10)
        assert state.cost_basis == Decimal(800) and state.cost_source == "lots"
        assert state.open_lots == 1

    def test_term_gains_value_the_lots_at_the_feeds_price(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _set(db_session, account, today() - 10 * D, {symbol: ("100", "700")})
        _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 400 * D, "60"), _lot(today() - 100 * D, "40")],
            as_of=today() - 9 * D,
        )
        result = portfolio.portfolio(db_session, account_id=account.id)
        [line] = result.accounts[0].lines
        assert line.long_term_gain == Decimal(600 - 480)
        assert line.short_term_gain == Decimal(400 - 320)


class TestVestFlow:
    def test_a_vest_on_the_feed_is_money_added(self, db_session: Session) -> None:
        from purser.investments import series

        account = _account(db_session)
        symbol = _symbol()
        other = _symbol()
        vest_day = today() - 30 * D
        _set(db_session, account, today() - 40 * D, {other: ("10", None)})
        _set(db_session, account, vest_day + D, {other: ("10", None), symbol: ("6", None)})
        capture = awards.AwardCaptureIn(
            account=str(account.id),
            as_of=today() - 2 * D,
            captured_at=now() - timedelta(minutes=30),
            completeness=captures.COMPLETE,
            awards=(
                awards.AwardIn(
                    grant_ref=f"G-{uuid.uuid4().hex[:6]}",
                    symbol=symbol,
                    granted_on=today() - 400 * D,
                    granted_quantity=Decimal(40),
                    schedule=(awards.VestIn(vest_date=vest_day, quantity=Decimal(10)),),
                ),
            ),
        )
        preview = awards.preview_awards(db_session, capture)
        awards.commit_awards(db_session, capture, expect_hash=preview.plan_hash, token=None)
        _capture(
            db_session,
            account,
            symbol,
            [_lot(vest_day, "6", ref="VEST-1", per_share="9.50")],
            as_of=today() - 3 * D,
        )
        start = today() - 45 * D

        def added() -> Decimal:
            db_session.flush()
            [one] = series.scope_series(db_session, [account], start, today()).accounts
            return sum((day.added for day in one.days[1:]), Decimal(0))

        before = added()
        awards.record_vest(
            db_session,
            award=capture.awards[0].grant_ref,
            account=str(account.id),
            vest_date=vest_day,
            gross_quantity=Decimal(10),
            withheld_quantity=Decimal(4),
            fmv=Decimal("9.50"),
            lot="VEST-1",
            token=None,
        )
        # Its net shares at its fair market value, on the set that shows them.
        assert added() - before == Decimal("57.0000")


def _movement(
    session: Session,
    account: Account,
    kind: str,
    symbol: str,
    quantity: str,
    on: date,
    *,
    ref: str | None = None,
    cancels: str | None = None,
) -> None:
    from purser import crypto
    from purser.feed import movements as feed_movements
    from purser.models import RawFetch, ShareMovement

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
            quantity=Decimal(quantity),
            cash_identity=uuid.uuid4().hex,
            source="plaid",
            identity_hash=feed_movements.identity(ref or uuid.uuid4().hex),
            cancels_ref=cancels,
            raw_fetch_id=fetch.id,
        )
    )
    session.flush()


def _vested(session: Session, *, vests: int = 1):  # type: ignore[no-untyped-def]
    """A feed account whose award vests 6 net shares at 9.50 (``vests``
    vests on one day), their lots captured but not linked yet."""
    account = _account(session)
    symbol, other = _symbol(), _symbol()
    vest_day = today() - 30 * D
    _set(session, account, today() - 40 * D, {other: ("10", None)})
    _set(session, account, vest_day + D, {other: ("10", None), symbol: (str(6 * vests), None)})
    capture = awards.AwardCaptureIn(
        account=str(account.id),
        as_of=today() - 2 * D,
        captured_at=now() - timedelta(minutes=30),
        completeness=captures.COMPLETE,
        awards=(
            awards.AwardIn(
                grant_ref=f"G-{uuid.uuid4().hex[:6]}",
                symbol=symbol,
                granted_on=today() - 400 * D,
                granted_quantity=Decimal(40),
                schedule=tuple(
                    awards.VestIn(vest_date=vest_day, quantity=Decimal(10), ordinal=n + 1)
                    for n in range(vests)
                ),
            ),
        ),
    )
    preview = awards.preview_awards(session, capture)
    awards.commit_awards(session, capture, expect_hash=preview.plan_hash, token=None)
    _capture(
        session,
        account,
        symbol,
        [_lot(vest_day, "6", ref=f"VEST-{n}", per_share="9.50") for n in range(vests)],
        as_of=today() - 3 * D,
    )
    return account, symbol, vest_day, capture.awards[0].grant_ref


def _link(session: Session, account, grant: str, vest_day: date, n: int = 0) -> None:  # type: ignore[no-untyped-def]
    awards.record_vest(
        session,
        award=grant,
        account=str(account.id),
        vest_date=vest_day,
        ordinal=n + 1,
        gross_quantity=Decimal(10),
        withheld_quantity=Decimal(4),
        fmv=Decimal("9.50"),
        lot=f"VEST-{n}",
        token=None,
    )


def _added(session: Session, account) -> Decimal:  # type: ignore[no-untyped-def]
    from purser.investments import series

    session.flush()
    [one] = series.scope_series(session, [account], today() - 45 * D, today()).accounts
    return sum((day.added for day in one.days[1:]), Decimal(0))


class TestVestFlowEdges:
    def test_a_cancelled_transfer_in_takes_no_vest(self, db_session: Session) -> None:
        account, symbol, vest_day, grant = _vested(db_session)
        _movement(db_session, account, "transfer_in", symbol, "6", vest_day, ref="T1")
        _movement(db_session, account, "cancel", symbol, "6", vest_day, cancels="T1")
        before = _added(db_session, account)
        _link(db_session, account, grant, vest_day)
        assert _added(db_session, account) - before == Decimal("57.0000")

    def test_one_transfer_in_absorbs_one_vest(self, db_session: Session) -> None:
        account, symbol, vest_day, grant = _vested(db_session, vests=2)
        _movement(db_session, account, "transfer_in", symbol, "6", vest_day)
        before = _added(db_session, account)
        _link(db_session, account, grant, vest_day, 0)
        _link(db_session, account, grant, vest_day, 1)
        assert _added(db_session, account) - before == Decimal("57.0000")

    def test_a_vest_on_a_hand_tracked_day_is_counted_by_its_history(
        self, db_session: Session
    ) -> None:
        """Feed, then hand-tracked across the vest, then the feed again: the
        hand-tracked count already brought the shares in, so linking the
        vest adds nothing."""
        from purser import ledger
        from purser.holdings import held
        from tests.test_lots_feed import _first_fetch

        account = _account(db_session)
        symbol, other = _symbol(), _symbol()
        vest_day = today() - 30 * D
        _set(db_session, account, today() - 40 * D, {other: ("10", None)})
        capture = awards.AwardCaptureIn(
            account=str(account.id),
            as_of=today() - 2 * D,
            captured_at=now() - timedelta(minutes=30),
            completeness=captures.COMPLETE,
            awards=(
                awards.AwardIn(
                    grant_ref=f"G-{uuid.uuid4().hex[:6]}",
                    symbol=symbol,
                    granted_on=today() - 400 * D,
                    granted_quantity=Decimal(40),
                    schedule=(awards.VestIn(vest_date=vest_day, quantity=Decimal(10)),),
                ),
            ),
        )
        preview = awards.preview_awards(db_session, capture)
        awards.commit_awards(db_session, capture, expect_hash=preview.plan_hash, token=None)
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal(6),
            as_of=vest_day,
            token=None,
        )
        _capture(
            db_session,
            account,
            symbol,
            [_lot(vest_day, "6", ref="VEST-0", per_share="9.50")],
            as_of=today() - 25 * D,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        _first_fetch(db_session, account, today() - 5 * D, {symbol: "6", other: "10"})
        own = held.own_days(db_session, account)
        assert own is not None and own(vest_day)
        before = _added(db_session, account)
        _link(db_session, account, capture.awards[0].grant_ref, vest_day)
        assert _added(db_session, account) - before == 0


def test_one_ticker_spelled_two_ways_is_priced_from_both_rows(db_session: Session) -> None:
    from purser.models import SecurityPrice

    account = _account(db_session)
    symbol = _symbol()
    db_session.add(
        SecurityPrice(
            symbol=symbol, price_date=today() - 40 * D, source="manual", close=Decimal(10)
        )
    )
    _set(
        db_session,
        account,
        today() - 20 * D,
        {symbol: ("60", None), f" {symbol.lower()}": ("40", None)},
    )
    db_session.add_all(
        [
            HoldingsSnapshot(
                account_id=account.id,
                as_of=today() - 10 * D,
                symbol=symbol,
                quantity=Decimal(64),
                market_value=Decimal(640),
            ),
            HoldingsSnapshot(
                account_id=account.id,
                as_of=today() - 10 * D,
                symbol=f" {symbol.lower()}",
                quantity=Decimal(40),
                market_value=Decimal(0),  # the overlay values it at 400
            ),
        ]
    )
    db_session.flush()
    _movement(db_session, account, "transfer_in", symbol, "4", today() - 12 * D)
    assert _added(db_session, account) == Decimal("40.0000")


def test_an_exact_count_with_a_lot_of_no_basis_reads_the_feed(db_session: Session) -> None:
    account = _account(db_session)
    symbol = _symbol()
    _set(db_session, account, today() - 10 * D, {symbol: ("100", "700")})
    capture = captures.LotCaptureIn(
        account=str(account.id),
        as_of=today() - 9 * D,
        captured_at=now() - timedelta(minutes=20),
        completeness=captures.COMPLETE,
        positions=(
            captures.SymbolIn(
                symbol=symbol,
                lots=(
                    captures.LotIn(acquired_on=today() - 400 * D, quantity=Decimal(100), ordinal=1),
                ),
            ),
        ),
    )
    planned = captures.preview(db_session, capture)
    captures.commit(db_session, capture, expect_hash=planned.plan_hash, token=None)
    line = _line(db_session, account, symbol)
    assert line.cost_basis == Decimal(700) and line.cost_source == "feed"


def test_the_lots_page_totals_its_lots_beside_the_holding(admin_client) -> None:  # type: ignore[no-untyped-def]
    """`lots_total` is what the lot rows add up to, over every open lot and
    whatever the page (#1324): beyond the feed's count it differs from the
    holding (`position`, the feed's figures); a sold-out lot adds nothing."""
    with db.get_sessionmaker()() as session:
        account = _account(session)
        symbol = _symbol()
        _set(session, account, today() - 10 * D, {symbol: ("50", "350")})
        _capture(
            session,
            account,
            symbol,
            [
                _lot(today() - 400 * D, "30", per_share="18"),
                _lot(today() - 100 * D, "20", per_share="24"),
            ],
            as_of=today() - 9 * D,
        )
        _set(session, account, today() - 2 * D, {symbol: ("40", "280")})
        session.commit()
        position = service.open_position(session, account.id, symbol)
        assert position is not None
        position_id = str(position.id)
    for params in ({"limit": 1}, {"limit": 1, "cursor": "1"}, {"show_closed": True}):
        page = admin_client.get(f"/positions/{position_id}/lots", params=params).json()
        assert Decimal(page["summary"]["over_count"]) == 10
        assert Decimal(page["position"]["quantity"]) == 40
        total = {key: Decimal(value) for key, value in page["lots_total"].items()}
        assert total == {
            "quantity": 50,
            "cost_basis": 1020,
            "market_value": 500,
            "unrealized_gain": -520,
        }
