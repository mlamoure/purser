"""The Tax tab's sales (#1346 PR A1, decision 369): every sale of a year
across the taxable accounts in scope, its totals by term, the feed accounts'
last lot import, and the year's sales as a CSV in Form 8949 column order.
Synthetic data only."""

import csv
import io
import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import lots, service
from purser.investments import tax
from purser.ledger import LedgerError, NotFoundError
from purser.models import Account, LotDisposition
from tests.conftest import now, today
from tests.test_lots_closed import _closed, _send
from tests.test_lots_closed import _setup as _feed_setup
from tests.test_lots_feed import D
from tests.test_lots_feed import _account as _feed_account
from tests.test_lots_service import _apply, _capture, _lot


def _year() -> int:
    """Last calendar year: every date below is fixed inside it, whatever
    day the suite runs."""
    return today().year - 1


def _symbol() -> str:
    return f"T{uuid.uuid4().hex[:7].upper()}"


def _manual(session: Session, *, name: str = "Index Brokerage", kind: str | None = None) -> Account:
    account = ledger.create_account(
        session,
        name=name,
        type_="brokerage",
        path=f"assets.tax_{uuid.uuid4().hex[:10]}",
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


def _two_lots(session: Session, account: Account) -> tuple[str, object]:
    """A position with lot A (10 at 10, two years back) and lot B (10 at 20,
    bought this year)."""
    y = _year()
    symbol = _symbol()
    _apply(
        session,
        _capture(
            account,
            symbol,
            [_lot("A", "10", date(y - 2, 3, 1), "10"), _lot("B", "10", date(y, 1, 10), "20")],
            as_of=date(y, 1, 31),
        ),
    )
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return symbol, position


def _sell(session: Session, account: Account, symbol: str, on: date, qty: str, price: str, **kw):
    return service.record_sale(
        session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=Decimal(qty),
        price=Decimal(price),
        trade_date=on,
        proceeds_to="none",
        token=None,
        **kw,
    )


def _sales(session: Session, account: Account, year: int | None = None) -> tax.Sales:
    return tax.sales(session, tax.scope(session, account_id=account.id), year or _year())


class TestRows:
    def test_a_sale_across_two_lots_is_a_row_per_lot_with_its_term(
        self, db_session: Session
    ) -> None:
        account = _manual(db_session)
        symbol, position = _two_lots(db_session, account)
        a = lots.resolve_lot(db_session, position, "A")
        b = lots.resolve_lot(db_session, position, "B")
        y = _year()
        sale = _sell(
            db_session,
            account,
            symbol,
            date(y, 6, 1),
            "9",
            "30",
            allocation=service.AllocationRequest(lots=((a, Decimal(5)), (b, Decimal(4)))),
        )
        found = _sales(db_session, account)
        assert sorted((r.term, r.quantity, r.cost_source) for r in found.rows) == [
            ("long", Decimal(5), "lot"),
            ("short", Decimal(4), "lot"),
        ]
        by_term = {r.term: r for r in found.rows}
        assert by_term["long"].proceeds == Decimal(150) and by_term["long"].cost_basis == Decimal(
            50
        )
        assert by_term["long"].realized_gain == Decimal(100)
        assert by_term["long"].acquired_on == date(y - 2, 3, 1)
        assert by_term["short"].realized_gain == Decimal(40)
        assert {r.event_id for r in found.rows} == {sale.event_id}
        assert all(r.origin == "event" and r.symbol == symbol for r in found.rows)
        assert found.totals["long"].realized_gain == Decimal(100)
        assert found.totals["short"].realized_gain == Decimal(40)
        assert found.sales == 1

    def test_a_transfer_out_and_a_reversed_sale_are_not_sales(self, db_session: Session) -> None:
        account = _manual(db_session)
        symbol, position = _two_lots(db_session, account)
        a = lots.resolve_lot(db_session, position, "A")
        y = _year()
        service.record_event(
            db_session,
            position_id=position.id,  # type: ignore[attr-defined]
            kind="transfer_out",
            occurred_on=date(y, 5, 1),
            quantity=Decimal(1),
            token=None,
            allocation=service.AllocationRequest(lots=((a, Decimal(1)),)),
        )
        sale = _sell(
            db_session,
            account,
            symbol,
            date(y, 6, 1),
            "2",
            "30",
            allocation=service.AllocationRequest(method="fifo"),
        )
        assert len(_sales(db_session, account).rows) == 1
        service.reverse_event(db_session, event_id=sale.event_id, token=None)
        found = _sales(db_session, account)
        assert found.rows == [] and found.sales == 0

    def test_a_sale_with_no_lots_is_costed_at_the_running_average(
        self, db_session: Session
    ) -> None:
        account = _manual(db_session)
        symbol = _symbol()
        y = _year()
        for on, price in ((date(y - 1, 1, 5), "10"), (date(y - 1, 6, 5), "20")):
            service.record_buy(
                db_session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal(10),
                price=Decimal(price),
                trade_date=on,
                token=None,
            )
        sale = _sell(db_session, account, symbol, date(y, 3, 1), "5", "25")
        [row] = _sales(db_session, account).rows
        assert row.event_id == sale.event_id and row.disposition_id is None
        assert row.cost_source == "average" and row.cost_basis == Decimal(75)
        assert row.proceeds == Decimal(125) and row.realized_gain == Decimal(50)
        assert row.term is None and row.acquired_on is None and row.lot_id is None
        found = _sales(db_session, account)
        assert found.totals["unknown"].realized_gain == Decimal(50)
        assert found.totals["short"].rows == 0 and found.totals["long"].rows == 0

    def test_a_sale_before_the_first_lot_is_a_sale_at_average_cost(
        self, db_session: Session
    ) -> None:
        account = _manual(db_session)
        symbol = _symbol()
        y = _year()
        service.record_buy(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal(10),
            price=Decimal(10),
            trade_date=date(y - 1, 1, 5),
            token=None,
        )
        _sell(db_session, account, symbol, date(y, 2, 1), "2", "15")
        _apply(
            db_session,
            _capture(
                account, symbol, [_lot("L", "8", date(y - 1, 1, 5), "10")], as_of=date(y, 4, 1)
            ),
        )
        [row] = _sales(db_session, account).rows
        assert row.cost_source == "average" and row.cost_basis == Decimal(20)
        assert row.realized_gain == Decimal(10) and row.term is None
        gains = lots.realized_gains(db_session, account_ref=str(account.id), year=y)
        assert _sales(db_session, account).sales == gains.sales == 1


class TestClosedLots:
    def test_closed_lots_with_proceeds_are_sales_and_a_repeat_is_one_row(
        self, db_session: Session
    ) -> None:
        account, symbol, _position = _feed_setup(db_session)
        from tests.test_lots_feed import _feed

        _feed(db_session, account, today() - 10 * D, {symbol: "70"})
        sold = today() - 12 * D
        row = _closed(
            today() - 400 * D,
            sold,
            "30",
            "450",
            external_ref="A",
            wash_sale_adjustment=Decimal("12.5"),
        )
        _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[row])
        _send(db_session, account, symbol, as_of=today() - 4 * D, closed=[row])
        # Shares that left with no proceeds are not a sale; a closed lot of
        # its own carries the broker's cost.
        # Sold the same day as the drawn lot, so both are in one year.
        own_sold = sold
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 3 * D,
            closed=[
                _closed(today() - 700 * D, today() - 20 * D, "5", None, cost="40"),
                _closed(today() - 900 * D, own_sold, "2", "90", cost="30"),
            ],
        )
        found = _sales(db_session, account, sold.year)
        [sale] = [r for r in found.rows if r.lot_id is not None]
        assert sale.origin == "capture" and sale.capture_id is not None
        # It drew on lot A, whose basis is known: the lot's basis.
        assert sale.cost_source == "lot" and sale.term == "long"
        assert sale.wash_sale_adjustment == Decimal("12.5")
        assert all(r.proceeds is not None for r in found.rows)
        [own] = [r for r in found.rows if r.lot_id is None]
        assert own.cost_source == "broker" and own.disposed_on == own_sold
        gains = lots.realized_gains(db_session, account_ref=str(account.id), year=sold.year)
        assert found.sales == gains.sales
        for term in ("short", "long"):
            assert found.totals[term].realized_gain == gains.by_term[term].realized_gain

    def test_a_voided_closed_lot_is_not_listed(self, db_session: Session) -> None:
        account, symbol, position = _feed_setup(db_session)
        sold = today() - 12 * D
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(today() - 700 * D, sold, "5", "90", cost="40")],
        )
        [row] = db_session.execute(
            select(LotDisposition).where(LotDisposition.position_id == position.id)
        ).scalars()
        assert len(_sales(db_session, account, sold.year).rows) == 1
        lots.void_closed(db_session, disposition_id=row.id, note=None, token=None)
        assert _sales(db_session, account, sold.year).rows == []


class TestScope:
    def test_only_taxable_accounts_are_covered_and_the_rest_named(
        self, clean_db: None, db_session: Session
    ) -> None:
        taxable = _manual(db_session, name="Index Brokerage")
        ira = _manual(db_session, name="Rollover IRA", kind="traditional_ira")
        y = _year()
        for account in (taxable, ira):
            symbol, _position = _two_lots(db_session, account)
            _sell(
                db_session,
                account,
                symbol,
                date(y, 6, 1),
                "1",
                "30",
                allocation=service.AllocationRequest(method="fifo"),
            )
        everything = tax.scope(db_session)
        assert [a.id for a in everything.covered] == [taxable.id]
        assert [a.id for a in everything.left_out] == [ira.id]
        found = tax.sales(db_session, everything, y)
        assert {r.account.id for r in found.rows} == {taxable.id}
        retirement = tax.scope(db_session, group="retirement")
        assert retirement.covered == [] and [a.id for a in retirement.left_out] == [ira.id]
        assert tax.sales(db_session, retirement, y).rows == []
        one = tax.scope(db_session, account_id=ira.id)
        assert one.covered == [] and [a.id for a in one.left_out] == [ira.id]

    def test_a_closed_taxable_account_keeps_its_sales(
        self, clean_db: None, db_session: Session
    ) -> None:
        account = _manual(db_session)
        symbol, _position = _two_lots(db_session, account)
        _sell(
            db_session,
            account,
            symbol,
            date(_year(), 6, 1),
            "1",
            "30",
            allocation=service.AllocationRequest(method="fifo"),
        )
        account.closed_at = now()
        db_session.flush()
        everything = tax.scope(db_session)
        assert [a.id for a in everything.covered] == [account.id]
        assert len(tax.sales(db_session, everything, _year()).rows) == 1

    def test_a_year_after_this_one_is_refused(self, db_session: Session) -> None:
        account = _manual(db_session)
        with pytest.raises(LedgerError):
            _sales(db_session, account, today().year + 1)
        with pytest.raises(NotFoundError):
            tax.scope(db_session, account_id=uuid.uuid4())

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
                symbol, _position = _two_lots(db_session, account)
                _sell(
                    db_session,
                    account,
                    symbol,
                    date(_year(), 6, 1),
                    "1",
                    "30",
                    allocation=service.AllocationRequest(method="fifo"),
                )
            db_session.flush()
            seen[0] = 0
            event.listen(migrated_engine, "before_cursor_execute", count)
            try:
                _sales(db_session, account)
            finally:
                event.remove(migrated_engine, "before_cursor_execute", count)
            counts.append(seen[0])
        assert counts[0] == counts[1], counts


class TestFeedAccounts:
    def test_a_feed_account_says_when_its_lots_were_last_imported(
        self, db_session: Session
    ) -> None:
        bare = _feed_account(db_session)
        assert [(f.account.id, f.lots_as_of) for f in _sales(db_session, bare).feed_accounts] == [
            (bare.id, None)
        ]
        account, symbol, _position = _feed_setup(db_session)
        [line] = _sales(db_session, account).feed_accounts
        assert line.lots_as_of == today() - 30 * D
        # A closed-only capture of one symbol is an import of the broker's lots too.
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 2 * D,
            closed=[_closed(today() - 700 * D, today() - 20 * D, "5", "90", cost="40")],
        )
        [line] = _sales(db_session, account).feed_accounts
        assert line.lots_as_of == today() - 2 * D

    def test_an_account_whose_holdings_are_entered_in_purser_has_no_line(
        self, db_session: Session
    ) -> None:
        assert _sales(db_session, _manual(db_session)).feed_accounts == []


def _row(**kw: object) -> tax.SaleRow:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "disposition_id": None,
        "event_id": None,
        "capture_id": None,
        "origin": "event",
        "account": Account(name="Index Brokerage"),
        "position_id": uuid.uuid4(),
        "symbol": "VTI",
        "lot_id": None,
        "quantity": Decimal("10.0000000000"),
        "acquired_on": date(2024, 1, 2),
        "disposed_on": date(2025, 3, 4),
        "proceeds": Decimal("800.0050"),
        "cost_basis": Decimal("1000.0049"),
        "realized_gain": Decimal("-199.9999"),
        "term": "long",
        "cost_source": "lot",
        "wash_sale_adjustment": None,
    }
    base.update(kw)
    return tax.SaleRow(**base)  # type: ignore[arg-type]


def _csv(rows: list[tax.SaleRow]) -> list[list[str]]:
    text = tax.form_8949_csv(rows)
    assert text.startswith("﻿")
    assert "\r\n" in text
    return list(csv.reader(io.StringIO(text[1:])))


class TestCsv:
    def test_columns_in_form_8949_order_then_part_and_account(self) -> None:
        [header, row] = _csv([_row()])
        assert header == [
            "(a) Description of property",
            "(b) Date acquired",
            "(c) Date sold or disposed of",
            "(d) Proceeds",
            "(e) Cost or other basis",
            "(f) Code",
            "(g) Amount of adjustment",
            "(h) Gain or (loss)",
            "Part",
            "Account",
        ]
        # Rounded half up to cents; (h) from the rounded cells.
        assert row == [
            "10 sh. VTI",
            "2024-01-02",
            "2025-03-04",
            "800.01",
            "1000.00",
            "",
            "",
            "-199.99",
            "II (long-term)",
            "Index Brokerage",
        ]

    def test_a_wash_sale_is_coded_w_and_added_back_only_above_zero(self) -> None:
        [_h, washed, zero] = _csv(
            [
                _row(
                    proceeds=Decimal(800),
                    cost_basis=Decimal(1000),
                    wash_sale_adjustment=Decimal(150),
                ),
                _row(
                    proceeds=Decimal(800),
                    cost_basis=Decimal(1000),
                    wash_sale_adjustment=Decimal(0),
                    disposed_on=date(2025, 3, 5),
                ),
            ]
        )
        assert washed[3:8] == ["800.00", "1000.00", "W", "150.00", "-50.00"]
        assert zero[3:8] == ["800.00", "1000.00", "", "", "-200.00"]

    def test_unknown_figures_are_empty_cells_never_guesses(self) -> None:
        [_h, no_cost, no_price, average, no_lot] = _csv(
            [
                _row(cost_source="average", term=None, acquired_on=None),
                _row(cost_basis=None, realized_gain=None, cost_source=None, term="short"),
                _row(proceeds=None, realized_gain=None, term="short", disposed_on=date(2025, 4, 1)),
                _row(
                    term=None,
                    acquired_on=None,
                    cost_basis=None,
                    realized_gain=None,
                    cost_source=None,
                    disposed_on=date(2025, 5, 1),
                ),
            ]
        )
        # Part I first, then the unknown term by sale date.
        assert no_cost[8] == "I (short-term)" and no_cost[4] == "" and no_cost[7] == ""
        assert no_price[3] == "" and no_price[7] == ""
        # Average cost is a valid basis only with an election Purser does not know.
        assert average[1] == "" and average[4] == "" and average[7] == ""
        assert average[3] == "800.01" and average[8] == "Unknown"
        assert no_lot[1] == "" and no_lot[8] == "Unknown"

    def test_plain_shares_and_a_guarded_account_name(self) -> None:
        [_h, row] = _csv([_row(quantity=Decimal("2.5000000000"), account=Account(name="=SUM(A1)"))])
        assert row[0] == "2.5 sh. VTI" and row[9] == "'=SUM(A1)"


@settings(max_examples=60, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["short", "long", None]),
            st.one_of(st.none(), st.decimals(min_value=0, max_value=10**6, places=4)),
            st.one_of(st.none(), st.decimals(min_value=0, max_value=10**6, places=4)),
            st.one_of(st.none(), st.decimals(min_value=0, max_value=10**4, places=4)),
        ),
        max_size=30,
    )
)
def test_totals_are_the_rows_summed_and_unknowns_are_counted(rows: list) -> None:
    built = [
        _row(
            term=term,
            proceeds=proceeds,
            cost_basis=cost,
            realized_gain=(proceeds - cost) if proceeds is not None and cost is not None else None,
            wash_sale_adjustment=wash,
        )
        for term, proceeds, cost, wash in rows
    ]
    totals = tax.totals(built)
    assert sum(t.rows for t in totals.values()) == len(built)
    for key, term in (("short", "short"), ("long", "long"), ("unknown", None)):
        mine = [r for r in built if r.term == term]
        known = [r for r in mine if r.proceeds is not None and r.cost_basis is not None]
        t = totals[key]
        assert t.rows == len(mine)
        assert t.without_gain == len(mine) - len(known)
        assert t.proceeds == sum((r.proceeds for r in known), Decimal(0))  # type: ignore[misc]
        assert t.cost_basis == sum((r.cost_basis for r in known), Decimal(0))  # type: ignore[misc]
        assert t.realized_gain == t.proceeds - t.cost_basis
        assert t.wash_sale_adjustment == sum(
            (r.wash_sale_adjustment or Decimal(0) for r in mine), Decimal(0)
        )


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def _api_setup(client: TestClient) -> tuple[str, str]:
    """A taxable account with one sale across two lots (last year)."""
    with db.get_sessionmaker()() as session:
        account = _manual(session)
        symbol, _position = _two_lots(session, account)
        _sell(
            session,
            account,
            symbol,
            date(_year(), 6, 1),
            "15",
            "30",
            allocation=service.AllocationRequest(method="fifo"),
        )
        session.commit()
        return str(account.id), symbol


def _bearer(client: TestClient, scopes: list[str]) -> dict[str, str]:
    r = client.post("/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}", "scopes": scopes})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


class TestRest:
    def test_the_sales_read_pages_rows_and_totals_everything(
        self, admin_client: TestClient
    ) -> None:
        account, symbol = _api_setup(admin_client)
        r = admin_client.get(
            "/investments/tax/sales", params={"account": account, "year": _year(), "limit": 1}
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["year"] == _year() and body["total"] == 2 and len(body["rows"]) == 1
        assert body["next_cursor"] == "1" and body["sales"] == 1
        assert [a["account_id"] for a in body["accounts"]] == [account]
        assert body["left_out"] == [] and body["feed_accounts"] == []
        assert body["totals"]["long"]["realized_gain"] == "200.0000"
        assert body["totals"]["short"]["realized_gain"] == "50.0000"
        rest = admin_client.get(
            "/investments/tax/sales",
            params={"account": account, "year": _year(), "cursor": body["next_cursor"]},
        ).json()
        rows = body["rows"] + rest["rows"]
        assert [row["symbol"] for row in rows] == [symbol, symbol] and rest["next_cursor"] is None
        assert {row["term"] for row in rows} == {"short", "long"}

    def test_refusals(self, admin_client: TestClient) -> None:
        account, _symbol = _api_setup(admin_client)
        future = admin_client.get(
            "/investments/tax/sales", params={"account": account, "year": today().year + 1}
        )
        assert future.status_code == 422
        missing = admin_client.get("/investments/tax/sales", params={"account": str(uuid.uuid4())})
        assert missing.status_code == 404
        both = admin_client.get(
            "/investments/tax/sales", params={"account": account, "group": "brokerage"}
        )
        assert both.status_code == 422
        write_only = _bearer(admin_client, ["write"])
        assert admin_client.get("/investments/tax/sales", headers=write_only).status_code == 403

    def test_withholding_drops_each_sales_amounts(self, admin_client: TestClient) -> None:
        account, _symbol = _api_setup(admin_client)
        reader = _bearer(admin_client, ["read"])
        r = admin_client.get(
            "/investments/tax/sales",
            params={"account": account, "year": _year(), "withhold": "amount"},
            headers=reader,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["withheld"] == ["amount"]
        for row in body["rows"]:
            assert "proceeds" not in row and "cost_basis" not in row
            assert "realized_gain" not in row
        # Totals are aggregates and stay exact.
        assert body["totals"]["long"]["realized_gain"] == "200.0000"

    def test_the_csv_downloads_the_year_and_its_call_says_amounts_left(
        self, admin_client: TestClient
    ) -> None:
        account, symbol = _api_setup(admin_client)
        reader = _bearer(admin_client, ["read"])
        r = admin_client.get(
            "/investments/tax/sales.csv",
            params={"account": account, "year": _year()},
            headers=reader,
        )
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        assert f'filename="purser-sales-{_year()}.csv"' in r.headers["content-disposition"]
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert len(rows) == 3 and rows[1][0] == f"5 sh. {symbol}"
        assert [row[8] for row in rows[1:]] == ["I (short-term)", "II (long-term)"]
        call = next(
            item
            for item in admin_client.get("/audit/activity", params={"view": "technical"}).json()[
                "items"
            ]
            if item["action"] == "GET /investments/tax/sales.csv"
        )
        assert "amount" in call["privacy"]["identifiable"], call

    def test_the_csv_refuses_to_withhold_its_amounts(self, admin_client: TestClient) -> None:
        account, _symbol = _api_setup(admin_client)
        r = admin_client.get(
            "/investments/tax/sales.csv",
            params={"account": account, "year": _year(), "withhold": "amount"},
            headers=_bearer(admin_client, ["read"]),
        )
        assert r.status_code == 422, r.text
        assert "withhold" in r.json()["detail"]
