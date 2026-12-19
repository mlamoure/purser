"""The Tax tab's lots not sold yet (#1346 PR A2, decision 369): each holding
of the taxable accounts with its counted lots summed, every lot by gain,
losses only, the lots turning long-term within 90 days, and what is left
out (shares not in a lot, lots beyond the feed's count, lots with no cost
or no price). Synthetic data only."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import lots, prices, service
from purser.investments import tax
from purser.models import Account
from tests.conftest import today
from tests.test_lots_closed import _setup as _feed_setup
from tests.test_lots_feed import D, _feed
from tests.test_lots_service import _apply, _capture, _lot


def _symbol() -> str:
    return f"U{uuid.uuid4().hex[:7].upper()}"


def _manual(session: Session, *, kind: str | None = None) -> Account:
    account = ledger.create_account(
        session,
        name="Index Brokerage",
        type_="brokerage",
        path=f"assets.unsold_{uuid.uuid4().hex[:10]}",
        actor_token_id=None,
    )
    ledger.update_account(
        session, account_id=account.id, holdings_source="manual", actor_token_id=None
    )
    if kind is not None:
        ledger.update_account(
            session, account_id=account.id, investment_kind=kind, actor_token_id=None
        )
    return account


def _priced(session: Session, symbol: str, close: str) -> None:
    prices.record_price(
        session,
        symbol=symbol,
        price_date=today() - timedelta(days=25),
        close=Decimal(close),
        token=None,
    )


def _holding(
    session: Session, account: Account, rows: list, *, close: str | None = "30"
) -> tuple[str, object]:
    symbol = _symbol()
    if close is not None:
        _priced(session, symbol, close)
    _apply(session, _capture(account, symbol, rows))
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return symbol, position


def _long_from(day: date) -> date:
    """An acquisition day whose lot is long from ``day`` (the day after
    its anniversary)."""
    anniversary = day - timedelta(days=1)
    return anniversary.replace(year=anniversary.year - 1)


def _unsold(session: Session, account: Account) -> tax.Unsold:
    return tax.unsold(session, tax.scope(session, account_id=account.id))


class TestLots:
    def test_each_lot_valued_at_the_close_by_term(self, db_session: Session) -> None:
        account = _manual(db_session)
        old = today() - timedelta(days=800)
        new = today() - timedelta(days=100)
        symbol, position = _holding(
            db_session, account, [_lot("A", "10", old, "10"), _lot("B", "10", new, "20")]
        )
        found = _unsold(db_session, account)
        [holding] = found.holdings
        assert holding.symbol == symbol and holding.position_id == position.id  # type: ignore[attr-defined]
        assert holding.lots_cost_basis == Decimal(300) and holding.lots_value == Decimal(600)
        assert holding.long_term_gain == Decimal(200) and holding.short_term_gain == Decimal(100)
        assert holding.not_in_lot == 0 and holding.over_count == 0
        by_term = {row.lot.term: row.lot for row in found.lots}
        assert by_term["long"].gain == Decimal(200) and by_term["long"].acquired_on == old
        assert by_term["short"].gain == Decimal(100)
        assert by_term["short"].long_from == lots.core_lots.anniversary(new) + timedelta(days=1)
        totals = tax.unsold_totals(row.lot for row in found.lots)
        assert (totals.short_term_gain, totals.long_term_gain) == (Decimal(100), Decimal(200))
        assert found.no_cost_lots == 0 and found.no_price_lots == 0

    def test_the_holdings_tab_term_split_is_unchanged(self, db_session: Session) -> None:
        """``unrealized_by_term`` is a sum of the same per-lot rows."""
        account = _manual(db_session)
        _held, position = _holding(
            db_session,
            account,
            [
                _lot("A", "10", today() - timedelta(days=800), "10"),
                _lot("B", "10", today() - timedelta(days=100), "20"),
            ],
        )
        from purser.core import holdings as core

        close = core.PricePoint(today(), Decimal(30), "manual")
        [terms] = lots.unrealized_by_term(
            db_session,
            {position.id: close},
            today=today(),  # type: ignore[attr-defined]
        ).values()
        assert (terms.short, terms.long) == (Decimal(100), Decimal(200))

    def test_losses_are_lots_worth_less_than_cost_largest_first(self, db_session: Session) -> None:
        account = _manual(db_session)
        _holding(
            db_session,
            account,
            [
                _lot("A", "10", today() - timedelta(days=800), "50"),  # -200
                _lot("B", "10", today() - timedelta(days=700), "35"),  # -50
                _lot("C", "10", today() - timedelta(days=600), "10"),  # +200
            ],
        )
        found = _unsold(db_session, account)
        assert [row.lot.gain for row in found.lots] == [Decimal(-200), Decimal(-50), Decimal(200)]
        assert [row.lot.gain for row in found.losses()] == [Decimal(-200), Decimal(-50)]
        assert tax.unsold_totals(row.lot for row in found.losses()).long_term_gain == Decimal(-250)

    def test_a_lot_with_no_cost_or_no_price_is_counted_and_never_valued_as_zero(
        self, db_session: Session
    ) -> None:
        account = _manual(db_session)
        _holding(
            db_session,
            account,
            [
                _lot("A", "10", today() - timedelta(days=800), "10"),
                _lot("B", "5", today() - timedelta(days=700), None),
            ],
        )
        _holding(
            db_session, account, [_lot("C", "4", today() - timedelta(days=50), "10")], close=None
        )
        found = _unsold(db_session, account)
        assert found.no_cost_lots == 1 and found.no_price_lots == 1
        totals = tax.unsold_totals(row.lot for row in found.lots)
        assert totals.rows == 3
        assert (totals.cost_basis, totals.value, totals.long_term_gain) == (
            Decimal(100),
            Decimal(300),
            Decimal(200),
        )
        assert totals.short_term_gain == 0
        no_price = next(h for h in found.holdings if h.market_value is None)
        # A gain Purser cannot work out is never a 0.
        assert no_price.short_term_gain is None and no_price.lots_value is None
        assert no_price.long_term_gain == 0  # no long-term lot
        assert no_price.lots_without_gain == 1
        # A row whose terms are a partial sum says how many lots it leaves out.
        partial = next(h for h in found.holdings if h.market_value is not None)
        assert partial.long_term_gain == Decimal(200) and partial.lots_without_gain == 1

    def test_shares_not_in_a_lot_are_named_and_the_lots_still_count(
        self, db_session: Session
    ) -> None:
        account = _manual(db_session)
        symbol, _position = _holding(
            db_session, account, [_lot("A", "10", today() - timedelta(days=800), "10")]
        )
        service.record_buy(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal(5),
            price=Decimal(30),
            trade_date=today() - timedelta(days=3),
            unallocated=True,
            token=None,
        )
        [holding] = _unsold(db_session, account).holdings
        assert holding.not_in_lot == Decimal(5) and holding.long_term_gain == Decimal(200)

    def test_a_holding_with_no_lots_is_a_row_with_its_value_and_no_terms(
        self, db_session: Session
    ) -> None:
        account = _manual(db_session)
        symbol = _symbol()
        _priced(db_session, symbol, "30")
        service.record_buy(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal(4),
            price=Decimal(20),
            trade_date=today() - timedelta(days=20),
            token=None,
        )
        found = _unsold(db_session, account)
        [holding] = found.holdings
        assert holding.lots == [] and holding.short_term_gain is None
        assert holding.lots_cost_basis is None and holding.not_in_lot == Decimal(4)
        assert holding.market_value == Decimal(120) and found.lots == []

    def test_lots_beyond_the_feed_count_are_left_out(self, db_session: Session) -> None:
        account, symbol, _position = _feed_setup(db_session)
        assert len(_unsold(db_session, account).lots) == 2
        _feed(db_session, account, today() - 2 * D, {symbol: "70"})  # sold, not captured yet
        found = _unsold(db_session, account)
        [holding] = found.holdings
        assert holding.over_count == Decimal(30) and holding.lots == []
        assert holding.short_term_gain is None and found.lots == []


class TestTurningLong:
    def test_lots_turning_long_within_ninety_days(self, db_session: Session) -> None:
        account = _manual(db_session)
        rows = [
            _lot(name, "1", _long_from(today() + timedelta(days=n)), "10")
            for name, n in (("T0", 0), ("T1", 1), ("T90", 90), ("T91", 91))
        ]
        _holding(db_session, account, rows)
        found = _unsold(db_session, account)
        soon = found.turning_long()
        assert [row.lot.long_from for row in soon] == [
            today() + timedelta(days=1),
            today() + timedelta(days=90),
        ]
        assert all(row.lot.term == "short" for row in soon)
        already = next(r for r in found.lots if r.lot.long_from == today())
        assert already.lot.term == "long"

    def test_a_feb_29_lot_turns_long_on_march_1(self, db_session: Session) -> None:
        account = _manual(db_session)
        _holding(db_session, account, [_lot("L", "1", date(2024, 2, 29), "10")])
        [row] = _unsold(db_session, account).lots
        assert row.lot.long_from == date(2025, 3, 1)


class TestScope:
    def test_only_open_taxable_accounts(self, clean_db: None, db_session: Session) -> None:
        taxable = _manual(db_session)
        ira = _manual(db_session, kind="roth_ira")
        for account in (taxable, ira):
            _holding(db_session, account, [_lot("A", "1", today() - timedelta(days=50), "10")])
        found = tax.unsold(db_session, tax.scope(db_session))
        assert {h.account.id for h in found.holdings} == {taxable.id}
        assert [a.id for a in found.scope.left_out] == [ira.id]

    def test_reads_are_bounded_whatever_the_positions(
        self, migrated_engine: Engine, db_session: Session
    ) -> None:
        account = _manual(db_session)
        counts = []
        seen = [0]

        def count(*_args: object) -> None:
            seen[0] += 1

        for _ in range(2):
            for _ in range(3):
                _holding(db_session, account, [_lot("A", "1", today() - timedelta(days=50), "10")])
            db_session.flush()
            seen[0] = 0
            event.listen(migrated_engine, "before_cursor_execute", count)
            try:
                _unsold(db_session, account)
            finally:
                event.remove(migrated_engine, "before_cursor_execute", count)
            counts.append(seen[0])
        assert counts[0] == counts[1], counts


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def _api_setup() -> str:
    with db.get_sessionmaker()() as session:
        account = _manual(session)
        _holding(
            session,
            account,
            [
                _lot("A", "10", today() - timedelta(days=800), "50"),
                _lot("B", "10", today() - timedelta(days=100), "20"),
            ],
        )
        session.commit()
        return str(account.id)


def _bearer(client: TestClient, scopes: list[str]) -> dict[str, str]:
    r = client.post("/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}", "scopes": scopes})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


class TestRest:
    def test_the_three_views(self, admin_client: TestClient) -> None:
        account = _api_setup()
        holding = admin_client.get("/investments/tax/unsold", params={"account": account})
        assert holding.status_code == 200, holding.text
        body = holding.json()
        assert body["view"] == "holding" and body["lots"] == []
        [row] = body["holdings"]
        assert row["lot_count"] == 2 and row["long_term_gain"] == "-200.0000"
        assert row["lots_without_gain"] == 0
        assert row["short_term_gain"] == "100.0000" and row["market_value"] == "600.0000"
        assert body["totals"]["long_term_gain"] == "-200.0000"
        lot = admin_client.get(
            "/investments/tax/unsold", params={"account": account, "view": "lot", "limit": 1}
        ).json()
        assert lot["total"] == 2 and lot["next_cursor"] == "1" and lot["holdings"] == []
        assert lot["lots"][0]["gain"] == "-200.0000" and lot["lots"][0]["term"] == "long"
        assert lot["totals"]["short_term_gain"] == "100.0000"  # over every page
        losses = admin_client.get(
            "/investments/tax/unsold", params={"account": account, "view": "losses"}
        ).json()
        assert [r["gain"] for r in losses["lots"]] == ["-200.0000"]
        assert losses["totals"]["rows"] == 1 and losses["totals"]["short_term_gain"] == "0"

    def test_withholding_drops_each_holding_and_lot_amount(self, admin_client: TestClient) -> None:
        account = _api_setup()
        reader = _bearer(admin_client, ["read"])
        for view, key in (("holding", "holdings"), ("lot", "lots")):
            r = admin_client.get(
                "/investments/tax/unsold",
                params={"account": account, "view": view, "withhold": "amount"},
                headers=reader,
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["withheld"] == ["amount"]
            for row in body[key]:
                assert not {
                    "market_value",
                    "lots_cost_basis",
                    "lots_value",
                    "short_term_gain",
                    "long_term_gain",
                    "cost_basis",
                    "value",
                    "gain",
                } & set(row), row
            assert body["totals"]["long_term_gain"] == "-200.0000"  # aggregates stay

    def test_refusals(self, admin_client: TestClient) -> None:
        account = _api_setup()
        bad = admin_client.get(
            "/investments/tax/unsold", params={"account": account, "view": "sold"}
        )
        assert bad.status_code == 422
        missing = admin_client.get("/investments/tax/unsold", params={"account": str(uuid.uuid4())})
        assert missing.status_code == 404
        assert (
            admin_client.get(
                "/investments/tax/unsold", headers=_bearer(admin_client, ["write"])
            ).status_code
            == 403
        )
