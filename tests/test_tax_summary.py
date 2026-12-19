"""The Tax tab's tiles (#1346 PR A3, decision 369): `GET /investments/tax`
and MCP `tax_summary`, each tile its table's total, the lots turning
long-term within 90 days, the year choices, and the tool fitted to its
bound. Synthetic data only."""

import json
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import prices, service
from purser.investments import tax
from purser.models import Account
from tests.conftest import today
from tests.test_lots_service import _apply, _capture, _lot
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_performance_flows import _flat


def _year() -> int:
    return today().year - 1


def _account(
    session: Session, *, name: str = "Index Brokerage", kind: str | None = None
) -> Account:
    account = ledger.create_account(
        session,
        name=name,
        type_="brokerage",
        path=f"assets.summary_{uuid.uuid4().hex[:10]}",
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


def _long_from(day: date) -> date:
    anniversary = day - timedelta(days=1)
    return anniversary.replace(year=anniversary.year - 1)


def _symbol() -> str:
    return f"S{uuid.uuid4().hex[:7].upper()}"


def _lots(session: Session, account: Account, rows: list, close: str = "30") -> str:
    symbol = _symbol()
    prices.record_price(
        session,
        symbol=symbol,
        price_date=today() - timedelta(days=25),
        close=Decimal(close),
        token=None,
    )
    _apply(session, _capture(account, symbol, rows))
    return symbol


def _world(session: Session) -> dict[str, Any]:
    """A taxable account with a long lot below cost, a short lot above it and
    a lot turning long in 30 days (price 30); last year a sale at average
    cost; two years back a dividend; and an IRA left out."""
    y = _year()
    broker = _account(session)
    ira = _account(session, name="Rollover IRA", kind="traditional_ira")
    _lots(
        session,
        broker,
        [
            _lot("A", "10", today() - timedelta(days=800), "50"),  # long -200
            _lot("B", "10", today() - timedelta(days=100), "20"),  # short +100
            _lot("T", "1", _long_from(today() + timedelta(days=30)), "10"),  # short +20
        ],
    )
    plain = _symbol()
    service.record_buy(
        session,
        account_ref=str(broker.id),
        symbol=plain,
        quantity=Decimal(10),
        price=Decimal(10),
        trade_date=date(y - 1, 1, 5),
        token=None,
    )
    service.record_sale(
        session,
        account_ref=str(broker.id),
        symbol=plain,
        quantity=Decimal(4),
        price=Decimal(25),
        trade_date=date(y, 3, 1),
        proceeds_to="none",
        token=None,
    )
    _flat(session, broker, "income.dividends", "40", date(y - 2, 3, 1))
    _flat(session, broker, "income.interest", "6", date(y, 5, 1))
    return {"broker": broker, "ira": ira}


class TestService:
    def test_each_tile_is_its_tables_total(self, clean_db: None, db_session: Session) -> None:
        world = _world(db_session)
        scope = tax.scope(db_session)
        y = _year()
        found = tax.summary(db_session, scope, y)
        sales = tax.sales(db_session, scope, y)
        unsold = tax.unsold(db_session, scope)
        assert found.sold.totals == sales.totals and found.sold.sales == sales.sales == 1
        assert found.sold.totals["unknown"].realized_gain == Decimal(60)
        assert found.not_sold == tax.unsold_totals(r.lot for r in unsold.lots)
        assert (found.not_sold.short_term_gain, found.not_sold.long_term_gain) == (
            Decimal(120),
            Decimal(-200),
        )
        assert found.losses == tax.unsold_totals(r.lot for r in unsold.losses())
        assert found.losses.rows == 1 and found.losses.long_term_gain == Decimal(-200)
        assert found.income == tax.income(db_session, scope, y)
        assert found.income.interest == Decimal(6)
        assert [r.symbol for r in found.turning_long] == [unsold.lots[0].symbol]
        assert [r.lot.long_from for r in found.turning_long] == [today() + timedelta(days=30)]
        assert [a.id for a in found.scope.left_out] == [world["ira"].id]
        this = today().year
        assert found.years == [this, this - 1, this - 3]

    def test_a_year_after_this_one_is_refused(self, db_session: Session) -> None:
        from purser.ledger import LedgerError

        account = _account(db_session)
        with pytest.raises(LedgerError):
            tax.summary(db_session, tax.scope(db_session, account_id=account.id), today().year + 1)


class TestRest:
    def test_the_tiles(self, admin_client: TestClient) -> None:
        with db.get_sessionmaker()() as s:
            _world(s)
            s.commit()
        r = admin_client.get("/investments/tax", params={"year": _year()})
        assert r.status_code == 200, r.text
        body = r.json()
        # Each tile's one figure is the server's (the app only draws, 332).
        # The headline is the two terms shown under it (revision 2 §2): the
        # sale with no term is counted apart.
        assert body["sold"] == {
            "gain": "0",
            "short_term_gain": "0",
            "long_term_gain": "0",
            "unknown_term_gain": "60.0000",
            "sales": 1,
            "without_gain": 0,
            "without_term": 1,
        }
        for tile in ("sold", "not_sold", "losses"):
            t = body[tile]
            assert Decimal(t["gain"]) == Decimal(t["short_term_gain"]) + Decimal(
                t["long_term_gain"]
            )
        assert body["not_sold"] == {
            "gain": "-80.0000",
            "short_term_gain": "120.0000",
            "long_term_gain": "-200.0000",
            "lots": 3,
        }
        assert body["losses"]["lots"] == 1 and body["losses"]["long_term_gain"] == "-200.0000"
        assert body["losses"]["gain"] == "-200.0000"
        assert body["income"] == {
            "total": "6.0000",
            "dividends": "0",
            "interest": "6.0000",
            "uncategorized_rows": 0,
        }
        assert [a["name"] for a in body["left_out"]] == ["Rollover IRA"]
        [soon] = body["turning_long"]
        assert soon["long_from"] == (today() + timedelta(days=30)).isoformat()
        assert soon["gain"] == "20.0000" and soon["term"] == "short"
        assert body["excluded"]["without_lots"] == 1  # the plain holding

    def test_withholding_drops_the_turning_lots_amounts_and_keeps_the_tiles(
        self, admin_client: TestClient
    ) -> None:
        with db.get_sessionmaker()() as s:
            _world(s)
            s.commit()
        token = admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()["token"]
        r = admin_client.get(
            "/investments/tax",
            params={"withhold": "amount"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["withheld"] == ["amount"]
        [soon] = body["turning_long"]
        assert not {"cost_basis", "value", "gain"} & set(soon), soon
        assert body["not_sold"]["short_term_gain"] == "120.0000"


# ---------------------------------------------------------------------------
# MCP tax_summary
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def _reader(admin_client: TestClient) -> str:
    return str(
        admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
    )


def _bound() -> int:
    from purser.mcp.tools_lots import TAX_SUMMARY_MAX_CHARS

    return TAX_SUMMARY_MAX_CHARS


class TestTool:
    def test_the_tool_answers_what_rest_answers(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        with db.get_sessionmaker()() as s:
            _world(s)
            s.commit()
        reader = _reader(admin_client)
        (tiles, sales, unsold, losses) = _mcp_call(
            live_server.url,
            reader,
            [
                ("tax_summary", {"year": _year()}),
                ("tax_summary", {"year": _year(), "section": "sales"}),
                ("tax_summary", {"section": "unsold"}),
                ("tax_summary", {"section": "losses"}),
            ],
        )
        rest = admin_client.get("/investments/tax", params={"year": _year()}).json()
        assert tiles["sold"]["unknown_term_gain"] == "60.00"
        assert tiles["sold"]["gain"] == "0.00" and tiles["income"]["total"] == "6.00"
        for tile in ("sold", "not_sold", "losses"):
            t = tiles[tile]
            assert Decimal(t["gain"]) == Decimal(t["short_term_gain"]) + Decimal(
                t["long_term_gain"]
            )
        assert tiles["not_sold"] == {
            "gain": "-80.00",
            "short_term_gain": "120.00",
            "long_term_gain": "-200.00",
            "lots": 3,
        }
        assert Decimal(tiles["losses"]["long_term_gain"]) == Decimal(
            rest["losses"]["long_term_gain"]
        )
        assert tiles["income"]["interest"] == "6.00" and tiles["years"] == rest["years"]
        assert [x["tax_treatment"] for x in tiles["left_out"]] == ["tax_deferred"]
        assert [x["gain"] for x in tiles["turning_long"]] == ["20.00"]
        assert tiles["truncated"] is False and "1099-B" in tiles["note"]
        [row] = sales["rows"]
        assert row["cost_source"] == "average" and row["realized_gain"] == "60.00"
        assert row["term"] is None and sales["totals"]["unknown"]["realized_gain"] == "60.00"
        assert [h["lots"] for h in unsold["rows"]] == [3, 0]
        assert unsold["rows"][0]["lots_without_gain"] == 0
        assert [lot["gain"] for lot in losses["rows"]] == ["-200.00"]
        for answer in (tiles, sales, unsold, losses):
            assert len(json.dumps(answer)) <= _bound()

    def test_lists_are_fitted_whole_and_paged(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        with db.get_sessionmaker()() as s:
            broker = _account(s)
            for n in range(12):
                _account(s, name=f"Retirement {n} " + "x" * 180, kind="roth_ira")
            _lots(
                s,
                broker,
                [
                    _lot(f"T{n}", "1", _long_from(today() + timedelta(days=n + 1)), "10")
                    for n in range(40)
                ],
            )
            s.commit()
        reader = _reader(admin_client)
        (tiles,) = _mcp_call(live_server.url, reader, [("tax_summary", {})])
        assert len(json.dumps(tiles)) <= _bound() and tiles["truncated"] is True
        assert tiles["left_out_omitted"] + len(tiles["left_out"]) == 12
        assert tiles["turning_long_omitted"] + len(tiles["turning_long"]) == 40
        assert len(tiles["turning_long"]) > 1  # the lots take room before the names
        assert "turning_long_next_offset" not in tiles and "left_out_next_offset" not in tiles
        # left_out shows whatever fits: one more name would break the bound.
        rest = admin_client.get("/investments/tax").json()["left_out"]
        if tiles["left_out_omitted"]:
            nxt = rest[len(tiles["left_out"])]
            path = admin_client.get(f"/accounts/{nxt['account_id']}").json()["path"]
            more = {
                **tiles,
                "left_out": [
                    *tiles["left_out"],
                    {"account": path, "name": nxt["name"], "tax_treatment": nxt["tax_treatment"]},
                ],
                "left_out_omitted": tiles["left_out_omitted"] - 1,
            }
            assert len(json.dumps(more)) > _bound()
        # Every lot turning long-term is reachable, a page at a time.
        soon: list[dict[str, Any]] = []
        offset_: int | None = 0
        while offset_ is not None:
            (page,) = _mcp_call(
                live_server.url,
                reader,
                [("tax_summary", {"section": "turning_long", "offset": offset_})],
            )
            assert len(json.dumps(page)) <= _bound()
            soon += page["rows"]
            offset_ = page.get("rows_next_offset")
        assert [lot["long_from"] for lot in soon] == [
            (today() + timedelta(days=n + 1)).isoformat() for n in range(40)
        ]
        pages: list[dict[str, Any]] = []
        offset: int | None = 0
        while offset is not None:
            (page,) = _mcp_call(
                live_server.url, reader, [("tax_summary", {"section": "unsold", "offset": offset})]
            )
            assert len(json.dumps(page)) <= _bound()
            pages.append(page)
            offset = page.get("rows_next_offset")
        assert sum(len(p["rows"]) for p in pages) == 1  # one holding: 40 lots in one row
        (losses,) = _mcp_call(live_server.url, reader, [("tax_summary", {"section": "losses"})])
        assert losses["rows"] == [] and losses["rows_omitted"] == 0

    def test_feed_accounts_say_when_their_lots_were_imported(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        from tests.test_lots_feed import _account as feed_account

        with db.get_sessionmaker()() as s:
            feed = feed_account(s)
            path = feed.path
            s.commit()
        reader = _reader(admin_client)
        (tiles, sales) = _mcp_call(
            live_server.url,
            reader,
            [("tax_summary", {}), ("tax_summary", {"section": "sales"})],
        )
        for answer in (tiles, sales):
            assert answer["feed_accounts"] == [{"account": path, "lots_as_of": None}]
            assert len(json.dumps(answer)) <= _bound()

    def test_withholding_drops_row_amounts(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        with db.get_sessionmaker()() as s:
            _world(s)
            s.commit()
        reader = _reader(admin_client)
        (tiles, sales, losses) = _mcp_call(
            live_server.url,
            reader,
            [
                ("tax_summary", {"withhold": ["amount"]}),
                ("tax_summary", {"year": _year(), "section": "sales", "withhold": ["amount"]}),
                ("tax_summary", {"section": "losses", "withhold": ["amount"]}),
            ],
        )
        assert not {"cost_basis", "value", "gain"} & set(tiles["turning_long"][0])
        assert not {"proceeds", "cost_basis", "realized_gain"} & set(sales["rows"][0])
        assert not {"cost_basis", "value", "gain"} & set(losses["rows"][0])
        assert tiles["not_sold"]["long_term_gain"] == "-200.00"  # aggregates stay
