"""The blended benchmark "Your target mix" (issue #1347, decision 374): one
ETF per class with a target weight, weighted by the scope's target,
rebalanced on every price date, given the same deposits; today's target
applied to the whole period; compared at the scope only.

Synthetic accounts, tickers and closes; every amount is a Decimal string.
Provider closes carry their total-return factors (decision 345), as the
daily price job leaves them."""

import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db
from purser.agent_ui import kinds
from purser.agent_ui.schemas import LotAnchor
from purser.api.investments import to_out
from purser.investments import performance
from purser.mcp.tools_holdings import _performance_headline
from purser.models import SecurityPrice
from tests.test_agent_holding_kinds import _holdings, _lot_id
from tests.test_investment_performance import _ago, _get, _ledger, _provider_closes, _tiingo

D = Decimal
NOTE = "today's target applied to the whole period"


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _target(admin_client: TestClient, mix: dict[str, str], **scope: str) -> None:
    resp = admin_client.put("/investments/allocation/target", json={"mix": mix, **scope})
    assert resp.status_code == 200, resp.text


def _class_etfs(admin_client: TestClient, etfs: dict[str, str]) -> None:
    resp = admin_client.put("/config", json={"price_class_benchmarks": etfs})
    assert resp.status_code == 200, resp.text


def _sixty_forty(admin_client: TestClient, session: Session) -> tuple[uuid.UUID, uuid.UUID]:
    """The ledger of the performance tests, a 60/40 target on every
    account, QSTK for US stocks rising 0.1% a day and QBND for bonds 0.02%
    a day, and QMIX: what the blend of the two is, by hand (each day
    0.6 x 1.001 + 0.4 x 1.0002 = 1.00068)."""
    a, b = _ledger(session)
    _tiingo(admin_client)
    _class_etfs(admin_client, {"us_stocks": "QSTK", "bonds": "QBND"})
    _target(admin_client, {"us_stocks": "60", "bonds": "40"})
    _provider_closes(session, "QSTK", 380, daily="1.001")
    _provider_closes(session, "QBND", 380, daily="1.0002")
    _provider_closes(session, "QMIX", 380, daily="1.00068")
    session.commit()
    return a, b


def _mix(body: dict) -> dict:  # type: ignore[type-arg]
    (bench,) = [b for b in body["benchmarks"] if b["symbol"] == "mix:target"]
    return bench  # type: ignore[no-any-return]


class TestTheBlend:
    def test_the_same_deposits_into_the_blend_are_the_hand_computed_blends(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        body = admin_client.get(
            "/investments/performance",
            params=[("period", "1y"), ("benchmark", "mix:target"), ("benchmark", "QMIX")],
        ).json()
        mine, hand = body["benchmarks"]
        assert mine["reason"] is None and hand["reason"] is None
        for key in ("end_value", "gain", "difference_points", "difference_value"):
            assert D(mine[key]).quantize(D("0.01")) == D(hand[key]).quantize(D("0.01")), key
        assert mine["return"]["value"] == hand["return"]["value"]
        assert D(mine["end_value"]) > D(body["figures"]["end_value"])

    def test_the_answer_names_the_blend_and_its_legs(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        bench = _mix(_get(admin_client, period="1y", benchmark="mix:target"))
        assert bench["name"] == "Your target mix"
        assert bench["note"] == NOTE
        assert bench["legs"] == [
            {"class": "us_stocks", "weight": "60", "symbol": "QSTK"},
            {"class": "bonds", "weight": "40", "symbol": "QBND"},
        ]
        assert bench["price_only"] is False
        # A symbol has no name, legs or note.
        (spy,) = _get(admin_client, period="1y", benchmark="QMIX")["benchmarks"]
        assert spy["name"] is None and spy["legs"] is None and spy["note"] is None

    def test_known_up_to_its_slowest_leg(self, admin_client: TestClient, session: Session) -> None:
        _sixty_forty(admin_client, session)
        session.add(
            SecurityPrice(
                symbol="QSTK",
                price_date=_ago(0),
                source="tiingo",
                close=D(10),
                total_return_factor=D(1),
            )
        )
        session.commit()
        assert _mix(_get(admin_client, period="1y", benchmark="mix:target"))["as_of"] == (
            _ago(1).isoformat()
        )

    def test_a_group_and_an_account_read_their_own_target(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b = _sixty_forty(admin_client, session)
        # The account's own target: all US stocks, so the blend is QSTK.
        _target(admin_client, {"us_stocks": "100"}, account_id=str(a))
        body = admin_client.get(
            "/investments/performance",
            params=[
                ("period", "1y"),
                ("account", str(a)),
                ("benchmark", "mix:target"),
                ("benchmark", "QSTK"),
            ],
        ).json()
        mine, stocks = body["benchmarks"]
        assert mine["legs"] == [{"class": "us_stocks", "weight": "100", "symbol": "QSTK"}]
        assert mine["return"]["value"] == stocks["return"]["value"]
        # The group has none: no group inherits the all-accounts target.
        group = _mix(_get(admin_client, period="1y", group="brokerage", benchmark="mix:target"))
        assert group["reason"] == "no_target"

    def test_a_leg_that_is_an_index_is_price_only(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        _class_etfs(admin_client, {"us_stocks": "QSTK", "bonds": "GSPC.INDX"})
        assert _mix(_get(admin_client, period="1y", benchmark="mix:target"))["price_only"] is True

    def test_no_leg_closes_by_the_opening(self, admin_client: TestClient, session: Session) -> None:
        """A leg whose closes start after the opening (none in the ten days
        before it): no level at the opening, ``no_closes``."""
        _ledger(session)
        _tiingo(admin_client)
        _class_etfs(admin_client, {"us_stocks": "QSTK", "bonds": "QLATE"})
        _target(admin_client, {"us_stocks": "60", "bonds": "40"})
        _provider_closes(session, "QSTK", 380)
        _provider_closes(session, "QLATE", 30)
        session.commit()
        assert _mix(_get(admin_client, period="1y", benchmark="mix:target"))["reason"] == (
            "no_closes"
        )


class TestNoBlend:
    def test_no_target(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        _tiingo(admin_client)
        bench = _mix(_get(admin_client, period="1y", benchmark="mix:target"))
        assert bench["reason"] == "no_target" and bench["end_value"] is None
        assert bench["name"] == "Your target mix" and bench["note"] == NOTE

    def test_a_tax_type_never_has_a_target(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        bench = _mix(
            _get(admin_client, period="1y", tax_treatment="taxable", benchmark="mix:target")
        )
        assert bench["reason"] == "no_target"

    def test_a_weighted_class_with_no_etf_is_named(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        _target(admin_client, {"us_stocks": "90", "commodities": "10"})
        bench = _mix(_get(admin_client, period="1y", benchmark="mix:target"))
        assert bench["reason"] == "no_class_benchmark"
        assert {"class": "commodities", "weight": "10", "symbol": None} in bench["legs"]

    def test_pending_until_every_leg_is_fetched(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        _class_etfs(admin_client, {"us_stocks": "QSTK", "bonds": "QNEW"})
        assert _mix(_get(admin_client, period="1y", benchmark="mix:target"))["reason"] == (
            "pending"
        )


class TestScopeOnly:
    def test_breakdown_rows_have_no_comparison(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        _provider_closes(session, "QHOLD", 380)
        session.commit()
        for by in ("account", "holding", "tax_treatment", "asset_class"):
            body = _get(admin_client, period="1y", breakdown=by, benchmark="mix:target")
            assert _mix(body)["reason"] is None
            assert body["rows"] and all(r["vs_benchmark_points"] is None for r in body["rows"])
        # A symbol still compares each row.
        rows = _get(admin_client, period="1y", breakdown="account", benchmark="QMIX")["rows"]
        assert any(r["vs_benchmark_points"] is not None for r in rows)

    def test_a_holding_and_a_lot_answer_scope_only(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b, position = _holdings(session)
        _tiingo(admin_client)
        _target(admin_client, {"us_stocks": "100"})
        _provider_closes(session, "QHOLD", 110, daily="1.001")
        _provider_closes(session, "VTI", 110)
        session.commit()
        holding = _get(
            admin_client, period="1y", account=str(a.id), symbol="QHOLD", benchmark="mix:target"
        )
        assert _mix(holding)["reason"] == "scope_only"
        assert holding["holding"]["benchmark_return"]["reason"] == "scope_only"
        lot = _lot_id(admin_client, position)
        body = _get(admin_client, lot=lot, benchmark="mix:target")
        assert _mix(body)["reason"] == "scope_only"
        assert body["lot"]["benchmark_return"] is None

    def test_the_portfolios_performance_columns_are_blank(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        _provider_closes(session, "QHOLD", 380)
        session.commit()
        body = admin_client.get(
            "/holdings/portfolio",
            params={"period": "1y", "benchmark": "mix:target", "group_by": "holding"},
        ).json()
        assert body["benchmark"]["symbol"] == "mix:target"
        assert body["benchmark"]["reason"] == "scope_only"
        assert body["benchmark"]["name"] == "Your target mix"
        for account in body["accounts"]:
            assert account["performance"]["vs_benchmark_points"] is None
            for line in account["lines"]:
                assert line["performance"]["vs_benchmark_points"] is None
        for section in body["sections"]:
            for holding in section["holdings"]:
                assert holding["performance"]["vs_benchmark_points"] is None

    def test_the_lots_read_refuses_the_token(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _a, _b, position = _holdings(session)
        resp = admin_client.get(
            f"/positions/{position}/lots", params={"returns": "true", "benchmark": "mix:target"}
        )
        assert resp.status_code == 422
        assert "the target mix compares a whole scope" in resp.text

    def test_a_lot_anchor_carries_the_blend_as_scope_only(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b, position = _holdings(session)
        lot = _lot_id(admin_client, position)
        facts = kinds._lot(
            session,
            LotAnchor(
                kind="lot",
                account_id=a.id,
                symbol="QHOLD",
                lot_id=uuid.UUID(lot),
                benchmark=["mix:target"],
            ),
        )
        assert facts["compared_with"] == ["Your target mix"]
        assert facts["benchmark_return"] is None
        assert facts["benchmark_reason"] == "scope_only"

    def test_a_holding_anchor_says_why_it_has_no_comparison(
        self, admin_client: TestClient, session: Session
    ) -> None:
        from purser.agent_ui.schemas import HoldingAnchor

        a, _b, _position = _holdings(session)
        facts = kinds._holding(
            session,
            HoldingAnchor(
                kind="holding",
                symbol="QHOLD",
                account_id=a.id,
                period="1y",
                benchmark=["mix:target"],
            ),
        )
        assert facts["compared_with"] == ["Your target mix"]
        assert facts["versus_points"] is None
        assert facts["benchmark_reason"] == "scope_only"

    def test_lot_returns_without_a_scope_are_scope_only(self, session: Session) -> None:
        info = performance.index_info(
            session, performance.TARGET_MIX, _ago(30), _ago(0), scope=None
        )
        assert info.reason == "scope_only" and info.index is None


class TestHeadline:
    def test_the_mcp_headline_names_the_legs_and_todays_target(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _sixty_forty(admin_client, session)
        result = performance.compute(session, period="1y", benchmarks=["mix:target"])
        out = to_out(result).model_dump(mode="json", by_alias=True, exclude_none=True)
        headline = _performance_headline(out)
        assert (
            "Your target mix (60% QSTK, 40% QBND; today's target applied to the whole period) "
            "with the same deposits" in headline
        )

    def test_the_figure_anchor_names_the_blend(
        self, admin_client: TestClient, session: Session
    ) -> None:
        from purser.agent_ui.schemas import FigureAnchor

        _sixty_forty(admin_client, session)
        facts = kinds._figure(
            session,
            FigureAnchor(kind="figure", figure="benchmark_return", benchmark=["mix:target"]),
        )
        label = "Your target mix (60% QSTK, 40% QBND; today's target applied to the whole period)"
        assert facts["compared_with"] == [label]
        assert facts["name"] == f"Benchmark return ({label})"
        assert facts["value"] is not None


def test_the_token_is_matched_before_symbol_parsing() -> None:
    assert performance.benchmark_symbol(" MIX:Target ") == performance.TARGET_MIX
    assert performance.benchmark_symbol(" vti ") == "VTI"
    with pytest.raises(ValueError):
        performance.benchmark_symbol("mix:other")


def test_today_applies_for_the_whole_period() -> None:
    assert performance.TODAYS_TARGET == NOTE
