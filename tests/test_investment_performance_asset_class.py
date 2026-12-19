"""Investment performance by asset class (#1345 PR B3, plan 2.4): one row
per class, built from the holding rows scaled by each security's mix, with
the scope's residual (account cash, income, fees, true-ups) in the Cash row,
so the rows add up to the scope.

Synthetic accounts, symbols, closes and mixes; every amount is a Decimal.
"""

from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import ledger
from purser.models import HoldingsSnapshot
from tests.test_investment_performance import (  # noqa: F401
    _ago,
    _get,
    _provider_closes,
    _tiingo,
    session,
)
from tests.test_performance_flows import _account, _close, _event, _flat, _position, _transfer

D = Decimal
FIELDS = ("start_value", "money_added", "joined", "gain", "end_value")


def _mix(client: TestClient, symbol: str, mix: dict[str, str] | None) -> None:
    resp = client.put("/investments/allocation/mix", json={"symbol": symbol, "mix": mix})
    assert resp.status_code == 200, resp.text


def _rows(client: TestClient, **params: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    body = _get(client, period="1y", benchmark="none", **params)
    return body, {r["key"]: r for r in body["rows"]}


def _ledger(session: Session) -> None:  # noqa: F811
    """A hand-tracked account: a 54/46 blend and an all-bonds fund bought in
    the period at prices that move, a fund nobody classified, and a dividend
    to the account's cash."""
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "50000", _ago(500))
    for symbol, close in (("QBLEND", "20"), ("QBOND", "10"), ("QOPEN", "10")):
        _close(session, symbol, close, _ago(500))
    _close(session, "QBLEND", "25", _ago(100))
    _close(session, "QBOND", "11", _ago(50))
    a = _account(session, "A")
    _transfer(session, checking, a, "10000", _ago(400))
    blend = _position(session, a, "QBLEND", "0", _ago(399))
    _event(session, blend, "buy", "100", _ago(300), price=D(20), funded_from="cash")
    bond = _position(session, a, "QBOND", "0", _ago(399))
    _event(session, bond, "buy", "50", _ago(200), price=D(10), funded_from="cash")
    other = _position(session, a, "QOPEN", "0", _ago(399))
    _event(session, other, "buy", "10", _ago(150), price=D(10), funded_from="cash")
    _flat(session, a, "income.dividends", "40", _ago(50))
    session.commit()


class TestByAssetClass:
    def test_the_rows_add_up_to_the_scope(self, admin_client: TestClient, session: Session) -> None:  # noqa: F811
        _ledger(session)
        _mix(admin_client, "QBLEND", {"us_stocks": "54", "international_stocks": "46"})
        _mix(admin_client, "QBOND", {"bonds": "100"})
        body, rows = _rows(admin_client, breakdown="asset_class")
        # Class order, Unclassified last; the residual is in Cash.
        assert list(rows) == ["us_stocks", "international_stocks", "bonds", "cash", "unclassified"]
        assert [r["name"] for r in body["rows"]] == [
            "US stocks",
            "International stocks",
            "Bonds",
            "Cash",
            "Unclassified",
        ]
        assert {r["kind"] for r in body["rows"]} == {"asset_class"}
        for field in FIELDS:
            assert sum(D(r[field]) for r in body["rows"]) == D(body["figures"][field]), field
        assert D(rows["us_stocks"]["gain"]) == D(270)  # 54% of (100 x 25 - 2000)
        assert D(rows["bonds"]["gain"]) == D(50)
        assert D(rows["unclassified"]["gain"]) == 0

    def test_a_blends_rows_are_its_holding_row_scaled(
        self,
        admin_client: TestClient,
        session: Session,  # noqa: F811
    ) -> None:
        _ledger(session)
        _mix(admin_client, "QBLEND", {"us_stocks": "54", "international_stocks": "46"})
        _mix(admin_client, "QBOND", {"bonds": "100"})
        _, by_holding = _rows(admin_client, breakdown="holding")
        _, rows = _rows(admin_client, breakdown="asset_class")
        fund = by_holding["QBLEND"]
        for key, weight in (("us_stocks", D("0.54")), ("international_stocks", D("0.46"))):
            for field in FIELDS:
                assert D(rows[key][field]) == D(fund[field]) * weight, (key, field)
            # The money-weighted return does not depend on the scale.
            assert rows[key]["return"]["value"] == fund["return"]["value"] is not None
            assert rows[key]["reason"] == fund["reason"]
        # A class of one holding, all in it: the holding's own row.
        bond = by_holding["QBOND"]
        assert rows["bonds"]["return"] == bond["return"]
        for field in FIELDS:
            assert D(rows["bonds"][field]) == D(bond[field]), field

    def test_the_residual_is_in_cash(self, admin_client: TestClient, session: Session) -> None:  # noqa: F811
        _ledger(session)
        _, rows = _rows(admin_client, breakdown="asset_class")
        # Nothing classified: every holding Unclassified, the rest Cash.
        assert list(rows) == ["cash", "unclassified"]
        _, by_holding = _rows(admin_client, breakdown="holding")
        cash_and_other = by_holding["other"]
        for field in FIELDS:
            assert D(rows["cash"][field]) == D(cash_and_other[field]), field
        assert D(rows["cash"]["gain"]) == D(40)  # the dividend
        assert rows["cash"].get("return") is None
        assert D(rows["unclassified"]["end_value"]) == D(2500 + 550 + 100)

    def test_a_fund_classified_as_cash_joins_the_cash_row(
        self,
        admin_client: TestClient,
        session: Session,  # noqa: F811
    ) -> None:
        _ledger(session)
        _mix(admin_client, "QOPEN", {"cash": "100"})
        body, rows = _rows(admin_client, breakdown="asset_class")
        _, by_holding = _rows(admin_client, breakdown="holding")
        assert D(rows["cash"]["end_value"]) == D(by_holding["other"]["end_value"]) + D(100)
        for field in FIELDS:
            assert sum(D(r[field]) for r in body["rows"]) == D(body["figures"][field]), field

    def test_a_lowercase_feed_symbol_typed_crypto_is_crypto(
        self,
        admin_client: TestClient,
        session: Session,  # noqa: F811
    ) -> None:
        plan = _account(session, "Plan", manual=False)
        for n, value in ((40, "1000"), (20, "1200"), (5, "1500")):
            session.add(
                HoldingsSnapshot(
                    account_id=plan.id,
                    as_of=_ago(n),
                    symbol="qcoin-usd",
                    quantity=D(2),
                    market_value=D(value),
                    source="feed",
                )
            )
        session.commit()
        resp = admin_client.put("/prices/symbols/QCOIN-USD", json={"kind": "crypto"})
        assert resp.status_code == 200, resp.text
        body, rows = _rows(admin_client, account=str(plan.id), breakdown="asset_class")
        assert "crypto" in rows and "unclassified" not in rows
        assert D(rows["crypto"]["end_value"]) == D(1500)
        for field in FIELDS:
            assert sum(D(r[field]) for r in body["rows"]) == D(body["figures"][field]), field

    def test_a_holding_has_no_breakdown_by_asset_class(
        self,
        admin_client: TestClient,
        session: Session,  # noqa: F811
    ) -> None:
        _ledger(session)
        resp = admin_client.get(
            "/investments/performance",
            params={"period": "1y", "symbol": "QBLEND", "breakdown": "asset_class"},
        )
        assert resp.status_code == 422, resp.text


class TestReviewFixes:
    def test_an_unknown_paid_out_keeps_the_known_ones(
        self,
        admin_client: TestClient,
        session: Session,  # noqa: F811
    ) -> None:
        """One holding with total-return data (its dividends paid out to
        cash) and one without, both all US stocks: the class keeps the known
        paid-out in its gain and says the rest is unknown."""
        _tiingo(admin_client)
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(500))
        _provider_closes(session, "QDIV", 200, daily="1.0001", close="10")
        _close(session, "QNOTR", "10", _ago(500))
        _close(session, "QNOTR", "13", _ago(10))
        a = _account(session, "A")
        _transfer(session, checking, a, "5000", _ago(400))
        _position(session, a, "QDIV", "100", _ago(150))
        _position(session, a, "QNOTR", "100", _ago(150))
        session.commit()
        for symbol in ("QDIV", "QNOTR"):
            _mix(admin_client, symbol, {"us_stocks": "100"})
        _, by_holding = _rows(admin_client, breakdown="holding")
        assert D(by_holding["QDIV"]["paid_out"]) > 0
        assert by_holding["QNOTR"].get("paid_out") is None
        body, rows = _rows(admin_client, breakdown="asset_class")
        us = rows["us_stocks"]
        assert D(us["gain"]) == D(by_holding["QDIV"]["gain"]) + D(by_holding["QNOTR"]["gain"])
        assert D(rows["cash"]["gain"]) == D(by_holding["other"]["gain"])
        assert us.get("paid_out") is None and us["reason"] == "no_total_return"
        for field in FIELDS:
            assert sum(D(r[field]) for r in body["rows"]) == D(body["figures"][field]), field

    def test_a_closed_accounts_holdings_stay_in_their_rows(
        self,
        admin_client: TestClient,
        session: Session,  # noqa: F811
    ) -> None:
        """The scope's figures end the day before its account closed; so do
        its rows, so the holding does not leave into Cash and other."""
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(500))
        _close(session, "QVTI", "20", _ago(500))
        _close(session, "QVTI", "25", _ago(100))
        a = _account(session, "A")
        _transfer(session, checking, a, "10000", _ago(400))
        _position(session, a, "QVTI", "100", _ago(399))
        _transfer(session, a, checking, "10000", _ago(31))
        session.commit()
        ledger.close_account(
            session, account_id=a.id, adjustment_category=None, token=None, closed_on=_ago(30)
        )
        session.commit()
        _mix(admin_client, "QVTI", {"us_stocks": "100"})
        for breakdown, key, cash in (
            ("holding", "QVTI", "other"),
            ("asset_class", "us_stocks", "cash"),
        ):
            body, rows = _rows(admin_client, account=str(a.id), breakdown=breakdown)
            assert D(rows[key]["end_value"]) == D(2500), breakdown
            assert D(rows[key]["joined"]) == 0, breakdown
            assert D(rows[cash]["end_value"]) == 0, breakdown
            for field in FIELDS:
                assert sum(D(r[field]) for r in body["rows"]) == D(body["figures"][field]), field
