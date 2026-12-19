"""The Investments page's Holdings tab (#1343): GET /holdings/portfolio for
a scope (an account group, or one account), its sections by account group,
by holding across accounts or by tax type, and each line's open lots'
unrealized gain by term.

Synthetic accounts, tickers and amounts; Decimal (as strings) throughout.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import db
from tests.conftest import today
from tests.test_feed_overlay import _ago, _feed_account, _row


def _sym(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:5].upper()}"


def _ok(resp: Any, status: int = 200) -> Any:
    assert resp.status_code == status, resp.text
    return resp.json()


def _manual(client: TestClient, name: str, kind: str) -> str:
    account = _ok(
        client.post(
            "/accounts",
            json={
                "name": name,
                "type": "brokerage",
                "path": f"assets.inv_{uuid.uuid4().hex[:10]}",
                "investment_kind": kind,
                "holdings_source": "manual",
            },
        ),
        201,
    )
    return str(account["id"])


def _buy(client: TestClient, position: str, days_ago: int, quantity: str, price: str) -> None:
    _ok(
        client.post(
            f"/positions/{position}/events",
            json={
                "kind": "buy",
                "occurred_on": (today() - timedelta(days=days_ago)).isoformat(),
                "quantity": quantity,
                "price": price,
                "funded_from": "none",
                "lot": {},
            },
        ),
        201,
    )


def _position(client: TestClient, account: str, symbol: str, days_ago: int) -> str:
    return str(
        _ok(
            client.post(
                f"/accounts/{account}/positions",
                json={
                    "symbol": symbol,
                    "as_of": (today() - timedelta(days=days_ago)).isoformat(),
                },
            ),
            201,
        )["id"]
    )


def _price(client: TestClient, symbol: str, close: str) -> None:
    _ok(
        client.post("/prices", json={"symbol": symbol, "date": today().isoformat(), "close": close})
    )


def _portfolio(client: TestClient, **query: str) -> dict[str, Any]:
    return _ok(client.get("/holdings/portfolio", params=query))  # type: ignore[no-any-return]


def _line(body: dict[str, Any], account: str, symbol: str) -> dict[str, Any]:
    [item] = [a for a in body["accounts"] if a["account_id"] == account]
    [line] = [line for line in item["lines"] if line["symbol"] == symbol]
    return line  # type: ignore[no-any-return]


def test_a_lines_lots_split_their_gain_by_term(admin_client: TestClient) -> None:
    account = _manual(admin_client, "Lots", "brokerage")
    fund = _sym("L")
    position = _position(admin_client, account, fund, 900)
    _buy(admin_client, position, 800, "10", "10")  # long: 10 shares, basis 100
    _buy(admin_client, position, 30, "5", "20")  # short: 5 shares, basis 100
    _price(admin_client, fund, "25")

    line = _line(_portfolio(admin_client, account=account), account, fund)
    assert Decimal(line["long_term_gain"]) == Decimal("150")  # 250 - 100
    assert Decimal(line["short_term_gain"]) == Decimal("25")  # 125 - 100
    assert Decimal(line["unrealized_gain"]) == Decimal("175")


def test_a_line_without_lots_has_no_term(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as session:
        plan = _feed_account(session)
        fund = _sym("F")
        _row(session, plan.id, _ago(1), fund, "4", "400", basis="300")
        session.commit()
        plan_id = str(plan.id)
    line = _line(_portfolio(admin_client, account=plan_id), plan_id, fund)
    assert Decimal(line["unrealized_gain"]) == Decimal("100")
    assert line["short_term_gain"] is None and line["long_term_gain"] is None


def test_a_term_with_a_lot_of_unknown_basis_is_not_guessed(admin_client: TestClient) -> None:
    account = _manual(admin_client, "Unknown", "brokerage")
    fund = _sym("U")
    position = _position(admin_client, account, fund, 900)
    _buy(admin_client, position, 30, "5", "20")
    [lot] = _ok(admin_client.get(f"/positions/{position}/lots"))["lots"]
    with db.get_sessionmaker()() as session:
        from purser.models import Lot

        row = session.get(Lot, uuid.UUID(lot["id"]))
        assert row is not None
        session.execute(
            Lot.__table__.update()
            .where(Lot.id == row.id)
            .values(cost_basis=None, basis_per_share=None, basis_source=None)
        )
        session.commit()
    _price(admin_client, fund, "25")
    line = _line(_portfolio(admin_client, account=account), account, fund)
    assert line["short_term_gain"] is None
    assert Decimal(line["long_term_gain"]) == 0  # no long-term lot: nothing to guess


def test_shares_outside_every_lot_leave_both_terms_unknown(admin_client: TestClient) -> None:
    """40 shares held 900 days in no lot beside a 5-share lot: neither term
    can be totalled without guessing the 40 shares' basis and term."""
    account = _manual(admin_client, "Outside", "brokerage")
    fund = _sym("O")
    position = str(
        _ok(
            admin_client.post(
                f"/accounts/{account}/positions",
                json={
                    "symbol": fund,
                    "as_of": (today() - timedelta(days=900)).isoformat(),
                    "quantity": "40",
                },
            ),
            201,
        )["id"]
    )
    _buy(admin_client, position, 30, "5", "20")
    _price(admin_client, fund, "25")
    line = _line(_portfolio(admin_client, account=account), account, fund)
    assert line["open_lots"] == 1
    assert line["short_term_gain"] is None and line["long_term_gain"] is None


def test_a_symbol_on_two_lines_of_one_account_is_one_holder(admin_client: TestClient) -> None:
    fund = _sym("D")
    with db.get_sessionmaker()() as session:
        plan = _feed_account(session)
        _row(session, plan.id, _ago(1), fund, "2", "200")
        _row(session, plan.id, _ago(1), fund, "3", "300")
        session.commit()
        plan_id = str(plan.id)
    body = _portfolio(admin_client, account=plan_id, group_by="holding")
    assert body["group_by"] == "holding"
    [row] = [h for h in body["sections"][0]["holdings"] if h["symbol"] == fund]
    assert row["account_ids"] == [plan_id]
    assert [p["account_id"] for p in row["parts"]] == [plan_id, plan_id]
    lines = body["accounts"][0]["lines"]
    assert {lines[p["line"]]["market_value"] for p in row["parts"]} == {"200.0000", "300.0000"}
    assert Decimal(row["market_value"]) == 500
    total = Decimal(body["accounts"][0]["total"])
    assert sorted(Decimal(p["weight_pct"]) for p in row["parts"]) == [
        (Decimal(v) / total * 100).quantize(Decimal("0.01")) for v in ("200", "300")
    ]


def test_a_section_mixing_currencies_has_no_total(admin_client: TestClient) -> None:
    from purser import ledger

    fund = _sym("X")
    with db.get_sessionmaker()() as session:
        dollars = _feed_account(session)
        euros = ledger.create_account(
            session,
            name="Euro plan",
            type_="brokerage",
            path=f"assets.plan_{uuid.uuid4().hex[:10]}",
            currency="EUR",
            actor_token_id=None,
        )
        session.flush()
        for account, value in ((dollars, "100"), (euros, "70")):
            _row(session, account.id, _ago(1), fund, "1", value, basis="50")
        session.commit()
        ids = {str(dollars.id), str(euros.id)}
    body = _portfolio(admin_client, group_by="holding")
    [everything] = body["sections"]
    assert everything["total"] is None and everything["unrealized_gain"] is None
    rows = [h for h in everything["holdings"] if h["symbol"] == fund]
    assert {r["currency"] for r in rows} == {"USD", "EUR"}  # never summed across currencies
    assert all(len(r["account_ids"]) == 1 for r in rows)
    assert {r["account_ids"][0] for r in rows} == ids


def test_a_holding_across_accounts_keeps_its_flags_and_leaves_a_missing_value_out(
    admin_client: TestClient,
) -> None:
    fund = _sym("Q")
    with db.get_sessionmaker()() as session:
        valued, unpriced = _feed_account(session), _feed_account(session)
        _row(session, valued.id, _ago(1), fund, "2", "100", basis="80")
        _row(session, unpriced.id, _ago(1), fund, "3", "0")  # no close: no price
        _row(session, unpriced.id, _ago(1), f"Plan trust {uuid.uuid4().hex[:4]}", "1", "0")
        session.commit()
        ids = {str(valued.id), str(unpriced.id)}
    body = _portfolio(admin_client, group_by="holding")
    [row] = [h for h in body["sections"][0]["holdings"] if h["symbol"] == fund]
    assert set(row["account_ids"]) == ids
    assert row["no_price"] is True and row["unpriceable"] is False
    assert Decimal(row["quantity"]) == 5 and Decimal(row["market_value"]) == 100
    assert row["price"] is None  # not every line is valued
    assert Decimal(row["unrealized_gain"]) == 20  # over the line whose gain is known
    trust = [h for h in body["sections"][0]["holdings"] if h["symbol"].startswith("Plan trust")]
    assert any(h["unpriceable"] for h in trust)


def test_scope_sections_and_holdings_across_accounts(admin_client: TestClient) -> None:
    taxable = _manual(admin_client, "Taxable", "brokerage")
    ira = _manual(admin_client, "IRA", "traditional_ira")
    roth = _manual(admin_client, "Roth", "roth_ira")
    fund, other = _sym("A"), _sym("B")
    for account, quantity in ((taxable, "10"), (ira, "4"), (roth, "6")):
        _buy(admin_client, _position(admin_client, account, fund, 400), 300, quantity, "10")
    _buy(admin_client, _position(admin_client, roth, other, 400), 300, "2", "50")
    _price(admin_client, fund, "12")
    _price(admin_client, other, "40")
    ours = {taxable, ira, roth}

    body = _portfolio(admin_client)
    assert {"brokerage", "retirement"} <= set(body["groups"])
    keys = [s["key"] for s in body["sections"]]
    assert keys == [k for k in ("brokerage", "retirement", "other") if k in keys]
    by_id = {a["account_id"]: a for a in body["accounts"]}
    assert by_id[ira]["investment_kind"] == "traditional_ira"
    assert by_id[ira]["tax_treatment"] == "tax_deferred"
    assert by_id[roth]["investment_group"] == "retirement"

    retirement = _portfolio(admin_client, group="retirement")
    ids = {a["account_id"] for a in retirement["accounts"]}
    assert {ira, roth} <= ids and taxable not in ids
    assert {a["investment_group"] for a in retirement["accounts"]} == {"retirement"}
    assert "brokerage" in retirement["groups"]  # the scope choices stay
    [section] = retirement["sections"]
    assert section["key"] == "retirement" and section["holdings"] == []
    if all(a["currency"] == section["currency"] for a in retirement["accounts"]):
        assert Decimal(section["total"]) == sum(
            (Decimal(a["total"]) for a in retirement["accounts"]), Decimal(0)
        )

    holding = _portfolio(admin_client, group="retirement", group_by="holding")
    [everything] = holding["sections"]
    assert everything["key"] == "all"
    [row] = [h for h in everything["holdings"] if h["symbol"] == fund]
    assert Decimal(row["quantity"]) == 10  # 4 in the IRA, 6 in the Roth
    assert Decimal(row["market_value"]) == 120 and Decimal(row["price"]) == 12
    assert Decimal(row["unrealized_gain"]) == 20 and Decimal(row["cost_basis"]) == 100
    assert set(row["account_ids"]) == {ira, roth}
    assert Decimal(row["short_term_gain"]) == 20 and Decimal(row["long_term_gain"]) == 0

    taxes = _portfolio(admin_client, group_by="tax_treatment")
    sections = {s["key"]: s for s in taxes["sections"]}
    assert ira in sections["tax_deferred"]["account_ids"]
    assert roth in sections["tax_free"]["account_ids"]
    [free] = [h for h in sections["tax_free"]["holdings"] if h["symbol"] == other]
    assert free["account_ids"] == [roth] and Decimal(free["market_value"]) == 80
    mine = [h for s in taxes["sections"] for h in s["holdings"] if set(h["account_ids"]) & ours]
    assert {h["symbol"] for h in mine} == {fund, other}


def test_one_account_scope_reads_a_closed_account(admin_client: TestClient) -> None:
    account = _manual(admin_client, "Closed", "brokerage")
    fund = _sym("C")
    _buy(admin_client, _position(admin_client, account, fund, 100), 50, "1", "10")
    _price(admin_client, fund, "10")
    _ok(admin_client.post(f"/accounts/{account}/close", json={}))
    assert account not in {a["account_id"] for a in _portfolio(admin_client)["accounts"]}
    [item] = _portfolio(admin_client, account=account)["accounts"]
    assert item["closed"] is True


@pytest.mark.parametrize("query", [{"group": "pension"}, {"group_by": "class"}])
def test_unknown_choices_are_refused(admin_client: TestClient, query: dict[str, str]) -> None:
    assert admin_client.get("/holdings/portfolio", params=query).status_code == 422


def test_a_lots_read_dates_the_capture_that_named_it(admin_client: TestClient) -> None:
    from tests.test_lots_api import ROWS, _as_of, _body, _commit

    account = _manual(admin_client, "Captured", "stock_plan")
    _commit(admin_client, account, _body("ACME", ROWS))
    [position] = _ok(admin_client.get(f"/accounts/{account}/positions"))
    lots = _ok(admin_client.get(f"/positions/{position['id']}/lots"))["lots"]
    lot = next(item for item in lots if item["external_ref"] == "LOT-A")
    detail = _ok(admin_client.get(f"/lots/{lot['id']}"))
    assert detail["plan_source"] == "capture"
    assert detail["plan_named_on"] == _as_of().isoformat()

    _ok(admin_client.patch(f"/lots/{lot['id']}", json={"plan": "Renamed"}))
    detail = _ok(admin_client.get(f"/lots/{lot['id']}"))
    assert (detail["plan_source"], detail["plan_named_on"]) == ("person", None)


def test_an_account_names_the_provider_its_feed_comes_from(admin_client: TestClient) -> None:
    from purser.models import Account, Connection

    with db.get_sessionmaker()() as session:
        plan = _feed_account(session)
        _row(session, plan.id, _ago(1), _sym("P"), "1", "10")
        connection = Connection(provider="plaid")
        session.add(connection)
        session.flush()
        stored = session.get(Account, plan.id)
        assert stored is not None
        stored.connection_id = connection.id
        session.commit()
        plan_id = str(plan.id)
    manual = _manual(admin_client, "No feed", "brokerage")
    by_id = {a["account_id"]: a for a in _portfolio(admin_client)["accounts"]}
    assert by_id[plan_id]["feed_provider"] == "plaid"
    assert by_id[manual]["feed_provider"] is None
