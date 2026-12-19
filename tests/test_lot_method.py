"""An account's default lot method for sales (#1346, decision 370; migration
0131): a ``sell`` recorded in Purser that names neither ``lot_method`` nor
``lots`` draws by the account's method when every share is in a lot on the
sale day. A sale with shares outside every lot, and every transfer out,
still name their lots. Synthetic data only: made-up symbols, prices and
references."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import batch as event_batch
from purser.holdings import lots, service
from purser.ledger import LedgerError
from purser.models import Account, AuditLog, LotDisposition, PositionEvent
from tests.conftest import today
from tests.test_lots_service import _apply, _broker, _capture, _lot, _symbol


def _account_with_lots(
    session: Session, method: str | None = None, *, basis: bool = True
) -> tuple[Account, str]:
    """A hand-tracked account holding 25 shares in three lots: R1 (10,
    oldest, 10 a share), R2 (10, 30 a share) and R3 (5, 20 a share; R2's
    day, after it). ``basis=False`` leaves R2 without a basis."""
    account = _broker(session)
    if method is not None:
        ledger.update_account(
            session, account_id=account.id, lot_method=method, actor_token_id=None
        )
    symbol = _symbol()
    _apply(
        session,
        _capture(
            account,
            symbol,
            [
                _lot("R1", "10", date(2023, 1, 5), "10"),
                _lot("R2", "10", date(2024, 6, 5), "30" if basis else None),
                _lot("R3", "5", date(2024, 6, 5), "20"),
            ],
        ),
    )
    return account, symbol


def _sell(session: Session, account: Account, symbol: str, quantity: str, **kw):  # type: ignore[no-untyped-def]
    return service.record_sale(
        session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=Decimal(quantity),
        price=Decimal("40"),
        trade_date=today(),
        proceeds_to="none",
        token=None,
        **kw,
    )


def _drawn(session: Session, event_id: uuid.UUID) -> list[tuple[uuid.UUID | None, Decimal, str]]:
    rows = session.execute(
        select(LotDisposition).where(LotDisposition.event_id == event_id)
    ).scalars()
    return sorted(((r.lot_id, r.quantity, r.method) for r in rows), key=str)


def _ref(session: Session, account: Account, symbol: str, ref: str) -> uuid.UUID:
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return lots.resolve_lot(session, position, ref)


class TestTheDefault:
    def test_a_covered_sale_draws_first_in_by_default(self, db_session: Session) -> None:
        account, symbol = _account_with_lots(db_session)
        assert account.lot_method == "fifo"
        sale = _sell(db_session, account, symbol, "4")
        r1 = _ref(db_session, account, symbol, "R1")
        assert _drawn(db_session, sale.event_id) == [(r1, Decimal(4), "fifo")]
        record = db_session.execute(
            select(AuditLog)
            .where(AuditLog.action == "position.record", AuditLog.entity_id == sale.position.id)
            .order_by(AuditLog.seq.desc())
            .limit(1)
        ).scalar_one()
        assert record.before_after["after"]["lot_method"] == "fifo"

    @pytest.mark.parametrize(("method", "ref"), [("lifo", "R3"), ("hifo", "R2")])
    def test_the_accounts_method_draws_when_set(
        self, db_session: Session, method: str, ref: str
    ) -> None:
        account, symbol = _account_with_lots(db_session, method)
        sale = _sell(db_session, account, symbol, "4")
        lot = _ref(db_session, account, symbol, ref)
        assert _drawn(db_session, sale.event_id) == [(lot, Decimal(4), method)]

    def test_a_named_method_or_named_lots_win(self, db_session: Session) -> None:
        account, symbol = _account_with_lots(db_session, "lifo")
        by_method = _sell(
            db_session, account, symbol, "2", allocation=service.AllocationRequest(method="fifo")
        )
        r1 = _ref(db_session, account, symbol, "R1")
        assert _drawn(db_session, by_method.event_id) == [(r1, Decimal(2), "fifo")]
        r2 = _ref(db_session, account, symbol, "R2")
        by_lots = _sell(
            db_session,
            account,
            symbol,
            "2",
            allocation=service.AllocationRequest(lots=((r2, Decimal(2)),)),
        )
        assert _drawn(db_session, by_lots.event_id) == [(r2, Decimal(2), "specific")]

    def test_hifo_with_a_lot_of_unknown_basis_is_still_refused(self, db_session: Session) -> None:
        account, symbol = _account_with_lots(db_session, "hifo", basis=False)
        with pytest.raises(service.LotRuleError) as exc:
            _sell(db_session, account, symbol, "1")
        assert exc.value.code == "hifo_unknown_basis"

    def test_more_than_the_lots_hold_is_still_insufficient(self, db_session: Session) -> None:
        account, symbol = _account_with_lots(db_session)
        with pytest.raises(service.LotRuleError) as exc:
            _sell(db_session, account, symbol, "26")
        assert exc.value.code == "insufficient_lots"


class TestStillNamed:
    def test_a_sale_with_shares_outside_every_lot_names_them(self, db_session: Session) -> None:
        account, symbol = _account_with_lots(db_session)
        position = service.open_position(db_session, account.id, symbol)
        assert position is not None
        service.record_event(
            db_session,
            position_id=position.id,
            kind="buy",
            occurred_on=today(),
            quantity=Decimal(2),
            price=Decimal("35"),
            unallocated=True,
            token=None,
        )
        with pytest.raises(service.LotRuleError) as exc:
            _sell(db_session, account, symbol, "1")
        assert exc.value.code == "allocation_required"

    def test_a_transfer_out_names_its_lots(self, db_session: Session) -> None:
        account, symbol = _account_with_lots(db_session)
        position = service.open_position(db_session, account.id, symbol)
        assert position is not None
        with pytest.raises(service.LotRuleError) as exc:
            service.record_event(
                db_session,
                position_id=position.id,
                kind="transfer_out",
                occurred_on=today(),
                quantity=Decimal(1),
                token=None,
            )
        assert exc.value.code == "allocation_required"


def test_a_batch_sale_draws_by_the_accounts_method(db_session: Session) -> None:
    account, symbol = _account_with_lots(db_session, "lifo")
    position = service.open_position(db_session, account.id, symbol)
    assert position is not None
    request = event_batch.BatchIn(
        position_id=position.id,
        items=(
            event_batch.BatchItem(
                kind="sell",
                occurred_on=today(),
                quantity=Decimal(3),
                price=Decimal("40"),
                proceeds_to="none",
            ),
        ),
    )
    preview = event_batch.record(db_session, request, token=None)
    assert preview.refusal is None
    event_batch.record(
        db_session, request, dry_run=False, expect_hash=preview.plan_hash, token=None
    )
    sale = db_session.execute(
        select(PositionEvent).where(
            PositionEvent.position_id == position.id, PositionEvent.kind == "sell"
        )
    ).scalar_one()
    r3 = _ref(db_session, account, symbol, "R3")
    assert _drawn(db_session, sale.id) == [(r3, Decimal(3), "lifo")]


def test_a_feed_accounts_closed_lots_ignore_it(db_session: Session) -> None:
    """The broker's closed lot names its own lot, whatever the account's
    method (decision 366)."""
    from tests.test_lots_closed import D, _closed, _lot_by_ref, _rows, _send
    from tests.test_lots_closed import _setup as _feed_setup
    from tests.test_lots_feed import _feed

    account, symbol, position = _feed_setup(db_session)
    ledger.update_account(db_session, account_id=account.id, lot_method="lifo", actor_token_id=None)
    _feed(db_session, account, today() - 10 * D, {symbol: "70"})
    _send(
        db_session,
        account,
        symbol,
        as_of=today() - 5 * D,
        closed=[_closed(today() - 400 * D, today() - 12 * D, "30", "450", external_ref="A")],
    )
    [row] = _rows(db_session, position)
    assert row.lot_id == _lot_by_ref(db_session, position, "A").id
    assert row.method == "specific"


class TestTheSetting:
    def test_only_a_brokerage_account_takes_one(self, db_session: Session) -> None:
        checking = ledger.create_account(
            db_session,
            name="Checking",
            type_="checking",
            path=f"assets.chk_{uuid.uuid4().hex[:8]}",
            actor_token_id=None,
        )
        assert checking.lot_method == "fifo"
        with pytest.raises(LedgerError, match="brokerage"):
            ledger.update_account(
                db_session, account_id=checking.id, lot_method="lifo", actor_token_id=None
            )
        account = _broker(db_session)
        with pytest.raises(LedgerError, match="lot_method"):
            ledger.update_account(
                db_session, account_id=account.id, lot_method="average", actor_token_id=None
            )

    def test_the_checks_refuse_another_method_off_brokerage(self, db_session: Session) -> None:
        checking = ledger.create_account(
            db_session,
            name="Checking",
            type_="checking",
            path=f"assets.chk_{uuid.uuid4().hex[:8]}",
            actor_token_id=None,
        )
        with pytest.raises(IntegrityError), db_session.begin_nested():
            db_session.execute(
                text("UPDATE accounts SET lot_method = 'lifo' WHERE id = :id"),
                {"id": checking.id},
            )
        account = _broker(db_session)
        with pytest.raises(IntegrityError), db_session.begin_nested():
            db_session.execute(
                text("UPDATE accounts SET lot_method = 'specific' WHERE id = :id"),
                {"id": account.id},
            )


def test_rest_sets_and_reads_it_with_write_scope_and_an_audit_row(
    admin_client: TestClient,
) -> None:
    def headers(scopes: list[str]) -> dict[str, str]:
        resp = admin_client.post(
            "/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}", "scopes": scopes}
        )
        assert resp.status_code == 201, resp.text
        return {"Authorization": f"Bearer {resp.json()['token']}"}

    broker = admin_client.post(
        "/accounts", json={"name": "Index Brokerage", "type": "brokerage", "path": "assets.ib"}
    ).json()["id"]
    checking = admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.chk"}
    ).json()["id"]
    assert admin_client.get(f"/accounts/{broker}").json()["lot_method"] == "fifo"
    reader, writer = headers(["read"]), headers(["read", "write"])
    assert (
        admin_client.patch(
            f"/accounts/{broker}", json={"lot_method": "hifo"}, headers=reader
        ).status_code
        == 403
    )
    done = admin_client.patch(f"/accounts/{broker}", json={"lot_method": "hifo"}, headers=writer)
    assert done.status_code == 200, done.text
    assert done.json()["lot_method"] == "hifo"
    refused = admin_client.patch(
        f"/accounts/{checking}", json={"lot_method": "lifo"}, headers=writer
    )
    assert refused.status_code == 422
    assert (
        admin_client.patch(
            f"/accounts/{broker}", json={"lot_method": "specific"}, headers=writer
        ).status_code
        == 422
    )
    with db.get_sessionmaker()() as s:
        rows = s.execute(
            select(AuditLog.before_after).where(
                AuditLog.action == "account.update", AuditLog.entity_id == uuid.UUID(broker)
            )
        ).scalars()
        changes = list(rows)
    assert any(
        c["before"].get("lot_method") == "fifo" and c["after"].get("lot_method") == "hifo"
        for c in changes
    )


def test_a_batch_preview_is_stale_once_the_accounts_method_changes(
    admin_client: TestClient,
) -> None:
    """The account's method is an input of a sale that names no lots, so the
    dry run's hash binds it: switched before the commit, the commit is 409
    `preview_stale` and draws nothing."""
    from tests.test_lots_api import ROWS, _body
    from tests.test_lots_api import _commit as _capture_lots

    broker = admin_client.post(
        "/accounts", json={"name": "Index Brokerage", "type": "brokerage", "path": "assets.ib"}
    ).json()["id"]
    assert (
        admin_client.patch(f"/accounts/{broker}", json={"holdings_source": "manual"}).status_code
        == 200
    )
    _capture_lots(admin_client, broker, _body("ACME", ROWS))
    position = admin_client.get(f"/accounts/{broker}/positions").json()[0]["id"]
    body = {
        "events": [
            {
                "kind": "sell",
                "occurred_on": today().isoformat(),
                "quantity": "2",
                "price": "150",
                "proceeds_to": "none",
            }
        ]
    }
    dry = admin_client.post(f"/positions/{position}/events/batch", json=body)
    assert dry.status_code == 200 and dry.json()["refused"] is None, dry.text
    assert admin_client.patch(f"/accounts/{broker}", json={"lot_method": "lifo"}).status_code == 200
    stale = admin_client.post(
        f"/positions/{position}/events/batch",
        json={**body, "dry_run": False, "expect_hash": dry.json()["plan_hash"]},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "preview_stale"
    events = admin_client.get(f"/positions/{position}/events").json()
    assert not any(e["kind"] == "sell" for e in events)
