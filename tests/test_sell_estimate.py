"""What if I sell (#1347 PR A, decision 371): an estimate of a sale the
person describes, drawn from the position's lots by the recording path's own
rules, at the latest close, recording nothing. Shares outside every lot are
named whenever they exist; a method never draws on them. Synthetic data only."""

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import cash as trade_cash
from purser.holdings import service
from purser.holdings.service import AllocationRequest, LotRuleError
from purser.investments import tax
from purser.models import (
    AuditLog,
    HoldingsSnapshot,
    Lot,
    LotDisposition,
    Position,
    PositionEvent,
)
from tests.conftest import today
from tests.test_lots_closed import _setup as _feed_setup
from tests.test_lots_feed import D, _feed
from tests.test_lots_service import _apply, _capture, _lot
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_tax_unsold import _holding, _manual, _priced, _symbol

OLD = 800  # days ago: a long-term lot
NEW = 100  # days ago: a short-term lot


def _two_lots(session: Session, *, close: str | None = "30"):  # type: ignore[no-untyped-def]
    """A hand-tracked account holding 20 shares in two lots: A (10 at 10,
    long) and B (10 at 20, short)."""
    account = _manual(session)
    symbol, position = _holding(
        session,
        account,
        [
            _lot("A", "10", today() - timedelta(days=OLD), "10"),
            _lot("B", "10", today() - timedelta(days=NEW), "20"),
        ],
        close=close,
    )
    return account, symbol, position


def _ids(session: Session, position) -> dict[str, uuid.UUID]:  # type: ignore[no-untyped-def]
    rows = session.execute(select(Lot).where(Lot.position_id == position.id)).scalars()
    return {lot.external_ref: lot.id for lot in rows}


def _unallocated_buy(session: Session, account, symbol: str, quantity: str, days: int) -> None:  # type: ignore[no-untyped-def]
    service.record_buy(
        session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=Decimal(quantity),
        price=Decimal(5),
        trade_date=today() - timedelta(days=days),
        unallocated=True,
        token=None,
    )


def _counts(session: Session) -> tuple[int, ...]:
    """Rows of what a sale or a capture would write, the audit log last."""
    return tuple(
        session.execute(select(func.count()).select_from(model)).scalar_one()
        for model in (PositionEvent, LotDisposition, Lot, HoldingsSnapshot, AuditLog)
    )


class TestMethods:
    def test_first_in_draws_the_oldest_lot_first_by_term(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        found = tax.sell_estimate(db_session, position, quantity=Decimal(15), method="fifo")
        assert found.method == "fifo" and found.estimated == Decimal(15)
        assert [(p.quantity, p.term) for p in found.lots] == [
            (Decimal(10), "long"),
            (Decimal(5), "short"),
        ]
        assert found.proceeds == Decimal(450) and found.price == Decimal(30)
        assert found.cost_basis == Decimal(200) and found.gain == Decimal(250)
        assert found.terms["long"].gain == Decimal(200) and found.terms["long"].quantity == 10
        assert found.terms["short"].gain == Decimal(50) and found.terms["short"].proceeds == 150
        assert found.not_in_lot == 0 and not found.lots_only and found.beyond_lots == 0
        assert found.count == Decimal(20) and found.lot_shares == Decimal(20)
        assert found.unallocated is None and found.no_basis_lots == 0

    def test_last_in_and_highest_cost(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        ids = _ids(db_session, position)
        for method in ("lifo", "hifo"):
            found = tax.sell_estimate(db_session, position, quantity=Decimal(5), method=method)
            [piece] = found.lots
            assert piece.lot_id == ids["B"] and piece.term == "short", method
            assert piece.cost_basis == Decimal(100) and piece.gain == Decimal(50)

    def test_no_method_is_the_accounts_lot_method(self, db_session: Session) -> None:
        account, _sym, position = _two_lots(db_session)
        ids = _ids(db_session, position)
        assert tax.sell_estimate(db_session, position, quantity=Decimal(5)).method == "fifo"
        ledger.update_account(
            db_session, account_id=account.id, lot_method="lifo", actor_token_id=None
        )
        found = tax.sell_estimate(db_session, position, quantity=Decimal(5))
        assert found.method == "lifo" and found.lots[0].lot_id == ids["B"]

    def test_each_lot_says_when_it_turns_long(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        found = tax.sell_estimate(db_session, position, quantity=Decimal(20), method="fifo")
        short = next(p for p in found.lots if p.term == "short")
        assert short.long_from == short.acquired_on.replace(
            year=short.acquired_on.year + 1
        ) + timedelta(days=1)
        assert short.lot_quantity_left == Decimal(10) and short.plan == "Plan A"

    def test_proceeds_are_the_recording_paths_figure(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session, close="30.005")
        found = tax.sell_estimate(db_session, position, quantity=Decimal("3.333"), method="fifo")
        assert found.proceeds == trade_cash.cash_amount(
            "sell", Decimal("3.333"), Decimal("30.005"), None
        )

    def test_nothing_is_written(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        before = _counts(db_session)
        tax.sell_estimate(db_session, position, quantity=Decimal(12), method="hifo")
        db_session.flush()
        assert _counts(db_session) == before


class TestSharesOutsideLots:
    def test_a_method_draws_on_lots_only_and_says_so(self, db_session: Session) -> None:
        """The review's case: 120 shares, 80 in two lots from last year and
        40 outside every lot. First in draws the lots, and the answer says
        40 shares are not in a lot."""
        account = _manual(db_session)
        symbol = _symbol()
        _priced(db_session, symbol, "30")
        _apply(
            db_session,
            _capture(
                account,
                symbol,
                [
                    _lot("A", "40", today() - timedelta(days=300), "10"),
                    _lot("B", "40", today() - timedelta(days=200), "10"),
                ],
            ),
        )
        _unallocated_buy(db_session, account, symbol, "40", 3)
        position = service.open_position(db_session, account.id, symbol)
        assert position is not None
        found = tax.sell_estimate(db_session, position, quantity=Decimal(40), method="fifo")
        assert found.count == Decimal(120) and found.not_in_lot == Decimal(40)
        assert found.lots_only and found.beyond_lots == 0 and found.estimated == Decimal(40)
        assert {p.term for p in found.lots} == {"short"}
        chosen = tax.sell_estimate(
            db_session, position, quantity=Decimal(40), lots=[(None, Decimal(40))]
        )
        assert chosen.method == "specific" and chosen.lots == []
        assert chosen.unallocated is not None and chosen.unallocated.quantity == Decimal(40)
        assert chosen.unallocated.proceeds == Decimal(1200)
        assert chosen.gain == 0 and chosen.terms["short"].quantity == 0

    def test_more_than_the_lots_hold_covers_the_lots(self, db_session: Session) -> None:
        account, symbol, position = _two_lots(db_session)
        _unallocated_buy(db_session, account, symbol, "5", 3)
        found = tax.sell_estimate(db_session, position, quantity=Decimal(23), method="fifo")
        assert found.estimated == Decimal(20) and found.beyond_lots == Decimal(3)
        assert found.not_in_lot == Decimal(5) and found.lots_only
        assert found.proceeds == Decimal(600)

    def test_too_many_unallocated_shares_is_coverage(self, db_session: Session) -> None:
        account, symbol, position = _two_lots(db_session)
        _unallocated_buy(db_session, account, symbol, "5", 3)
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(db_session, position, quantity=Decimal(6), lots=[(None, Decimal(6))])
        assert exc.value.code == "coverage"


class TestChosenLots:
    def test_chosen_lots_and_their_figures(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        ids = _ids(db_session, position)
        found = tax.sell_estimate(
            db_session,
            position,
            quantity=Decimal(7),
            lots=[(ids["B"], Decimal(4)), (ids["A"], Decimal(3))],
        )
        assert found.method == "specific"
        assert [(p.lot_id, p.quantity) for p in found.lots] == [
            (ids["B"], Decimal(4)),
            (ids["A"], Decimal(3)),
        ]
        assert found.terms["short"].gain == Decimal(40) and found.terms["long"].gain == Decimal(60)

    def test_pieces_short_of_the_quantity_are_refused(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        ids = _ids(db_session, position)
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(
                db_session, position, quantity=Decimal(7), lots=[(ids["A"], Decimal(3))]
            )
        assert exc.value.code == "allocation"

    def test_a_lot_named_twice_or_overdrawn(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        ids = _ids(db_session, position)
        with pytest.raises(LotRuleError) as twice:
            tax.sell_estimate(
                db_session,
                position,
                quantity=Decimal(2),
                lots=[(ids["A"], Decimal(1)), (ids["A"], Decimal(1))],
            )
        assert twice.value.code == "allocation"
        with pytest.raises(LotRuleError) as over:
            tax.sell_estimate(
                db_session, position, quantity=Decimal(11), lots=[(ids["A"], Decimal(11))]
            )
        assert over.value.code == "overdrawn"

    def test_method_and_lots_together_are_refused(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        ids = _ids(db_session, position)
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(
                db_session,
                position,
                quantity=Decimal(1),
                method="fifo",
                lots=[(ids["A"], Decimal(1))],
            )
        assert exc.value.code == "allocation"


class TestRefusals:
    def test_no_lots(self, db_session: Session) -> None:
        account = _manual(db_session)
        symbol = _symbol()
        _priced(db_session, symbol, "30")
        _unallocated_buy(db_session, account, symbol, "5", 3)
        position = service.open_position(db_session, account.id, symbol)
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(db_session, position, quantity=Decimal(1), method="fifo")  # type: ignore[arg-type]
        assert exc.value.code == "no_lots"

    def test_more_than_held(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(db_session, position, quantity=Decimal(21), method="fifo")
        assert exc.value.code == "more_than_held"

    def test_a_quantity_must_be_positive(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session)
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(db_session, position, quantity=Decimal(0), method="fifo")
        assert exc.value.code == "quantity"

    def test_highest_cost_needs_every_basis(self, db_session: Session) -> None:
        account = _manual(db_session)
        _sym, position = _holding(
            db_session,
            account,
            [
                _lot("A", "10", today() - timedelta(days=OLD), None),
                _lot("B", "10", today() - timedelta(days=NEW), "20"),
            ],
        )
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(db_session, position, quantity=Decimal(5), method="hifo")  # type: ignore[arg-type]
        assert exc.value.code == "hifo_unknown_basis"
        found = tax.sell_estimate(db_session, position, quantity=Decimal(15), method="fifo")  # type: ignore[arg-type]
        assert found.no_basis_lots == 1 and found.lots[0].gain is None
        assert found.cost_basis == Decimal(100) and found.gain == Decimal(50)
        assert found.terms["long"].quantity == 0 and found.terms["short"].quantity == 5

    def test_no_close(self, db_session: Session) -> None:
        _account, _sym, position = _two_lots(db_session, close=None)
        found = tax.sell_estimate(db_session, position, quantity=Decimal(5), method="fifo")
        assert found.price is None and found.reason == "no_price"
        assert found.proceeds is None and found.gain is None and found.cost_basis is None
        assert found.terms is None  # unknown, never 0
        assert found.lots[0].cost_basis == Decimal(50) and found.lots[0].proceeds is None


class TestFeed:
    def test_a_feed_account_counts_the_feeds_shares(self, db_session: Session) -> None:
        _account, _sym, position = _feed_setup(db_session)
        found = tax.sell_estimate(db_session, position, quantity=Decimal(70), method="fifo")
        assert found.holdings_source == "feed" and found.count == Decimal(100)
        assert [p.quantity for p in found.lots] == [Decimal(60), Decimal(10)]
        assert found.price == Decimal(10)

    def test_lots_beyond_the_feeds_count_have_no_estimate(self, db_session: Session) -> None:
        account, symbol, position = _feed_setup(db_session)
        _feed(db_session, account, today() - 2 * D, {symbol: "70"})
        with pytest.raises(LotRuleError) as exc:
            tax.sell_estimate(db_session, position, quantity=Decimal(10), method="fifo")
        assert exc.value.code == "over_count"

    def test_a_lot_captured_today_is_drawable_from_tomorrow(self, db_session: Session) -> None:
        account = _manual(db_session)
        symbol = _symbol()
        _priced(db_session, symbol, "30")
        _apply(
            db_session,
            _capture(account, symbol, [_lot("A", "10", today() - timedelta(days=OLD), "10")]),
        )
        _apply(
            db_session,
            _capture(
                account,
                symbol,
                [
                    _lot("A", "10", today() - timedelta(days=OLD), "10"),
                    _lot("C", "5", today() - timedelta(days=NEW), "10"),
                ],
                as_of=today(),
            ),
        )
        position = service.open_position(db_session, account.id, symbol)
        found = tax.sell_estimate(db_session, position, quantity=Decimal(15), method="fifo")  # type: ignore[arg-type]
        assert found.from_tomorrow == Decimal(5) and found.lot_shares == Decimal(10)
        assert found.estimated == Decimal(10) and found.beyond_lots == Decimal(5)


# ---------------------------------------------------------------------------
# The estimate is what recording the sale would write
# ---------------------------------------------------------------------------

_PROPERTY = settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_lots = st.lists(
    st.tuples(
        st.integers(min_value=1, max_value=40),  # shares
        st.integers(min_value=30, max_value=1500),  # days ago
        st.integers(min_value=100, max_value=9000),  # cents a share
    ),
    min_size=1,
    max_size=4,
)


def _scenario(session: Session, lots: list[tuple[int, int, int]], outside: int):  # type: ignore[no-untyped-def]
    account = _manual(session)
    symbol = _symbol()
    _priced(session, symbol, "37.17")
    rows = [
        _lot(f"L{i}", str(q), today() - timedelta(days=days), str(Decimal(cents) / 100))
        for i, (q, days, cents) in enumerate(lots)
    ]
    _apply(session, _capture(account, symbol, rows))
    if outside:
        _unallocated_buy(session, account, symbol, str(outside), 3)
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return account, symbol, position


def _recorded(
    session: Session, account, symbol: str, quantity: Decimal, allocation: AllocationRequest
):  # type: ignore[no-untyped-def]
    sale = service.record_sale(
        session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=quantity,
        price=Decimal("37.17"),
        trade_date=today(),
        token=None,
        dry_run=True,
        allocation=allocation,
    )
    return sorted(
        (str(d.lot_id), d.quantity, d.cost_basis, d.proceeds, d.realized_gain, d.term)
        for d in sale.dispositions
    )


def _estimated(found: tax.SellEstimate) -> list:  # type: ignore[type-arg]
    rows = [
        (str(p.lot_id), p.quantity, p.cost_basis, p.proceeds, p.gain, p.term) for p in found.lots
    ]
    if found.unallocated is not None:
        rows.append(
            ("None", found.unallocated.quantity, None, found.unallocated.proceeds, None, None)
        )
    return sorted(rows)


@_PROPERTY
@given(
    lots=_lots,
    method=st.sampled_from(["fifo", "lifo", "hifo"]),
    share=st.integers(min_value=1, max_value=100),
)
def test_a_covered_holdings_estimate_is_its_recorded_sale(
    migrated_engine: Engine, lots: list[tuple[int, int, int]], method: str, share: int
) -> None:
    """On a holding whose shares are all in lots, an estimate by a method
    draws exactly the dispositions recording that sale writes."""
    with db.get_sessionmaker()() as session:
        account, symbol, position = _scenario(session, lots, 0)
        held = sum(q for q, _d, _c in lots)
        quantity = max(Decimal(1), (Decimal(held) * share / 100).quantize(Decimal(1)))
        note(f"{method} {quantity} of {held}")
        before = _counts(session)
        found = tax.sell_estimate(session, position, quantity=quantity, method=method)
        assert _counts(session) == before
        assert not found.lots_only
        assert _estimated(found) == _recorded(
            session, account, symbol, quantity, AllocationRequest(method=method)
        )
        session.rollback()


@_PROPERTY
@given(
    lots=_lots,
    outside=st.integers(min_value=1, max_value=30),
    take=st.lists(st.integers(min_value=0, max_value=40), min_size=5, max_size=5),
)
def test_a_partly_covered_holdings_chosen_estimate_is_its_recorded_sale(
    migrated_engine: Engine,
    lots: list[tuple[int, int, int]],
    outside: int,
    take: list[int],
) -> None:
    """On a holding with shares outside every lot, an estimate naming lots
    and 'unallocated' shares draws what recording that sale writes."""
    with db.get_sessionmaker()() as session:
        account, symbol, position = _scenario(session, lots, outside)
        lot_ids = sorted(
            session.execute(select(Lot).where(Lot.position_id == position.id)).scalars(),
            key=lambda lot: lot.external_ref,
        )
        pairs: list[tuple[uuid.UUID | None, Decimal]] = []
        for lot, (q, _d, _c), n in zip(lot_ids, lots, take, strict=False):
            if n % (q + 1):
                pairs.append((lot.id, Decimal(n % (q + 1))))
        if take[-1] % (outside + 1):
            pairs.append((None, Decimal(take[-1] % (outside + 1))))
        if not pairs:
            pairs = [(None, Decimal(1))]
        quantity = sum((q for _i, q in pairs), Decimal(0))
        note(f"{pairs}")
        found = tax.sell_estimate(session, position, quantity=quantity, lots=pairs)
        assert found.lots_only and found.not_in_lot == Decimal(outside)
        assert _estimated(found) == _recorded(
            session, account, symbol, quantity, AllocationRequest(lots=tuple(pairs))
        )
        session.rollback()


# ---------------------------------------------------------------------------
# REST and MCP
# ---------------------------------------------------------------------------


def _api_setup() -> tuple[str, str, dict[str, str]]:
    with db.get_sessionmaker()() as session:
        account, symbol, position = _two_lots(session)
        _unallocated_buy(session, account, symbol, "4", 3)
        ids = {k: str(v) for k, v in _ids(session, position).items()}
        session.commit()
        return str(position.id), symbol, ids


def _bearer(client: TestClient, scopes: list[str]) -> dict[str, str]:
    r = client.post("/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}", "scopes": scopes})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


class TestRest:
    def test_a_read_token_estimates(self, admin_client: TestClient) -> None:
        position, symbol, _refs = _api_setup()
        r = admin_client.post(
            f"/positions/{position}/sell-estimate",
            json={"quantity": "15", "method": "fifo"},
            headers=_bearer(admin_client, ["read"]),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["symbol"] == symbol and body["method"] == "fifo"
        assert Decimal(body["quantity"]) == 15 and Decimal(body["estimated"]) == 15
        assert Decimal(body["not_in_lot"]) == 4 and body["lots_only"] is True
        assert body["proceeds"] == "450.00" and Decimal(body["gain"]) == 250
        assert Decimal(body["terms"]["long"]["gain"]) == 200
        assert [lot["term"] for lot in body["lots"]] == ["long", "short"]
        assert body["lots"][0]["plan"] == "Plan A"

    def test_chosen_lots_and_unallocated(self, admin_client: TestClient) -> None:
        position, _sym, ids = _api_setup()
        r = admin_client.post(
            f"/positions/{position}/sell-estimate",
            json={
                "quantity": "5",
                "lots": [
                    {"lot_id": ids["A"], "quantity": "2"},
                    {"lot_id": "unallocated", "quantity": "3"},
                ],
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["method"] == "specific" and Decimal(body["unallocated"]["quantity"]) == 3
        assert Decimal(body["unallocated"]["proceeds"]) == 90

    def test_refusals_carry_their_code(self, admin_client: TestClient) -> None:
        position, _sym, ids = _api_setup()
        url = f"/positions/{position}/sell-estimate"
        cases = [
            ({"quantity": "99", "method": "fifo"}, "more_than_held"),
            ({"quantity": "5", "lots": [{"lot_id": "unallocated", "quantity": "5"}]}, "coverage"),
            ({"quantity": "5", "lots": [{"lot_id": ids["A"], "quantity": "3"}]}, "allocation"),
        ]
        for body, code in cases:
            r = admin_client.post(url, json=body)
            assert r.status_code == 422, r.text
            assert r.json()["detail"]["code"] == code, r.text
        both = admin_client.post(
            url,
            json={
                "quantity": "1",
                "method": "fifo",
                "lots": [{"lot_id": ids["A"], "quantity": "1"}],
            },
        )
        assert both.status_code == 422, both.text
        unknown = admin_client.post(
            f"/positions/{uuid.uuid4()}/sell-estimate", json={"quantity": "1"}
        )
        assert unknown.status_code == 404, unknown.text

    def test_withholding_drops_lot_amounts_and_plans_and_keeps_totals(
        self, admin_client: TestClient
    ) -> None:
        position, _sym, _refs = _api_setup()
        r = admin_client.post(
            f"/positions/{position}/sell-estimate",
            params={"withhold": "amount,description"},
            json={"quantity": "15", "method": "fifo"},
            headers=_bearer(admin_client, ["read"]),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        for lot in body["lots"]:
            assert not {"cost_basis", "proceeds", "gain", "plan"} & set(lot), lot
        assert Decimal(body["gain"]) == 250 and Decimal(body["terms"]["short"]["gain"]) == 50

    def test_nothing_is_written_but_the_reads_call_row(self, admin_client: TestClient) -> None:
        position, _sym, _refs = _api_setup()
        reader = _bearer(admin_client, ["read"])
        with db.get_sessionmaker()() as session:
            before = _counts(session)
        r = admin_client.post(
            f"/positions/{position}/sell-estimate",
            json={"quantity": "3", "method": "hifo"},
            headers=reader,
        )
        assert r.status_code == 200, r.text
        with db.get_sessionmaker()() as session:
            after = _counts(session)
            assert after[:-1] == before[:-1]
            assert after[-1] == before[-1] + 1
            row = session.execute(
                select(AuditLog).order_by(AuditLog.at.desc()).limit(1)
            ).scalar_one()
            assert row.action == "POST /positions/{position_id}/sell-estimate"
            assert row.kind == "read"  # a read with a body, never a write

    def test_unknown_gains_are_null(self, admin_client: TestClient) -> None:
        with db.get_sessionmaker()() as session:
            _account, _sym, held = _two_lots(session, close=None)
            session.commit()
            position = str(held.id)
        r = admin_client.post(
            f"/positions/{position}/sell-estimate", json={"quantity": "3", "method": "fifo"}
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["terms"] is None and body["gain"] is None and body["proceeds"] is None
        assert body["reason"] == "no_price"

    def test_an_empty_lots_list_is_refused(self, admin_client: TestClient) -> None:
        position, _sym, _refs = _api_setup()
        r = admin_client.post(
            f"/positions/{position}/sell-estimate", json={"quantity": "1", "lots": []}
        )
        assert r.status_code == 422, r.text


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def _reader(admin_client: TestClient) -> str:
    r = admin_client.post("/tokens", json={"name": f"r-{uuid.uuid4().hex[:6]}", "scopes": ["read"]})
    return str(r.json()["token"])


class TestMcp:
    def test_the_answer(self, live_server: LiveServer, admin_client: TestClient) -> None:
        position, symbol, ids = _api_setup()
        with db.get_sessionmaker()() as session:
            held = session.get(Position, uuid.UUID(position))
            assert held is not None
            account = str(held.account_id)
        data, chosen = _mcp_call(
            live_server.url,
            _reader(admin_client),
            [
                (
                    "sell_estimate",
                    {"account": account, "symbol": symbol, "quantity": "15", "method": "fifo"},
                ),
                (
                    "sell_estimate",
                    {
                        "account": account,
                        "symbol": symbol,
                        "quantity": "3",
                        "lots": [
                            {"lot": ids["B"], "quantity": "2"},
                            {"lot": "unallocated", "quantity": "1"},
                        ],
                    },
                ),
            ],
        )
        assert data["estimated"] == "15" and data["not_in_lot"] == "4" and data["lots_only"]
        assert data["terms"]["long"]["gain"] == "200.00" and data["proceeds"] == "450.00"
        assert "records nothing" in data["note"] and "1099-B" in data["note"]
        assert [lot["term"] for lot in data["lots"]] == ["long", "short"]
        assert chosen["method"] == "specific" and chosen["unallocated"]["quantity"] == "1"

    def test_the_answer_is_bounded_in_whole_rows(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        from purser.mcp.tools_lots import SELL_ESTIMATE_MAX_CHARS

        with db.get_sessionmaker()() as session:
            account = _manual(session)
            symbol = _symbol()
            _priced(session, symbol, "30")
            rows = [
                _lot(f"R{i}", "1", today() - timedelta(days=30 + i), "10", plan="P" * 200)
                for i in range(150)
            ]
            _apply(session, _capture(account, symbol, rows))
            session.commit()
            account_id = str(account.id)
        args = {"account": account_id, "symbol": symbol, "quantity": "150", "method": "fifo"}
        reader = _reader(admin_client)
        [data] = _mcp_call(live_server.url, reader, [("sell_estimate", args)])
        assert len(json.dumps(data)) <= SELL_ESTIMATE_MAX_CHARS
        assert data["lots_omitted"] > 0 and data["truncated"] is True
        assert data["terms"]["short"]["quantity"] == "150"
        [page] = _mcp_call(
            live_server.url,
            reader,
            [("sell_estimate", {**args, "offset": data["lots_next_offset"]})],
        )
        assert page["lots"][0]["acquired_on"] != data["lots"][0]["acquired_on"]

    def test_the_headline_never_reads_an_unknown_gain_as_zero(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        from tests.test_privacy import _call_all

        with db.get_sessionmaker()() as session:
            unpriced, _p1, _h1 = _two_lots(session, close=None)
            no_cost = _manual(session)
            symbol = _symbol()
            _priced(session, symbol, "30")
            _apply(
                session,
                _capture(no_cost, symbol, [_lot("A", "10", today() - timedelta(days=OLD), None)]),
            )
            session.commit()
            first = (str(unpriced.id), _p1)
            second = (str(no_cost.id), symbol)
        bad_ref, closed, costless = _call_all(
            live_server.url,
            _reader(admin_client),
            [
                (
                    "sell_estimate",
                    {
                        "account": first[0],
                        "symbol": first[1],
                        "quantity": "1",
                        "lots": [{"lot": "NO-SUCH-REF", "quantity": "1"}],
                    },
                ),
                ("sell_estimate", {"account": first[0], "symbol": first[1], "quantity": "3"}),
                ("sell_estimate", {"account": second[0], "symbol": second[1], "quantity": "4"}),
            ],
        )
        # The tool's error, after the client's "Error calling tool …: " prefix.
        assert bad_ref["error"] and "sell_estimate': allocation: " in bad_ref["text"][0], bad_ref
        headline = closed["text"][0]
        assert "no close yet" in headline and "0.00" not in headline, headline
        assert closed["structured"]["terms"] is None
        headline = costless["text"][0]
        assert "1 lot with no cost basis is left out" in headline, headline
        assert "gain 0.00" not in headline, headline
