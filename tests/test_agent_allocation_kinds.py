"""Ask your agent on Allocation (#1345 PR D, decisions 331 and 349): the
``allocation`` kind (the mix, a class, the location grid, what is
unclassified and one unclassified fund) and the ``asset_mix`` chart, against
the synthetic ledger of ``tests/test_allocation.py``. Every figure the agent
is given is the allocation service's, read again when the request is sent,
never what the page showed; a request reads each scope's mix once."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from purser import db
from purser.investments import allocation
from purser.models import Account
from tests.test_agent_requests import QUEUE
from tests.test_allocation import PLAN_FUND, World, _ago, _brokerage, _feed, _mix, _world

D = Decimal


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _ask(
    client: TestClient,
    *anchors: dict[str, Any],
    status: int = 201,
    mode: str = "question",
) -> dict[str, Any]:
    response = client.post(
        QUEUE,
        json={
            "mode": mode,
            "text": "What is in here?",
            "anchors": list(anchors),
            "view": {"route": "/investments", "filters": {"tab": "allocation", "period": "1y"}},
        },
    )
    assert response.status_code == status, response.text
    return response.json()


def _mix_of(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/investments/allocation", params=params)
    assert response.status_code == 200, response.text
    return response.json()


class TestAllocation:
    def test_the_agent_gets_the_servers_mix_not_the_pages(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _world(session)
        page = _mix_of(admin_client)
        assert D(page["total"]) == D(3680)
        # QUNC is classified after the page read: the page's mix is stale.
        _mix(session, "QUNC", bonds="100")
        session.commit()
        request = _ask(
            admin_client, {"kind": "allocation", "view": "mix", "label": "Asset mix · $3,680"}
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == "Asset mix · All investment accounts"
        prompt = request["prompt"]
        assert '"total": "3680.00"' in prompt
        # QUNC's 180 joins Bonds: 9% of TDF's 1500 is 135, plus 180.
        assert '{"class": "Bonds", "share": "8.6%", "value": "315.00"}' in prompt
        assert "$3,680" not in prompt
        # Past days use today's mixes, and the facts say so.
        assert '"mixes": "today\'s mixes applied to past holdings"' in prompt
        assert "Start with: asset_mix, list_holdings, investment_performance, read_series" in prompt
        assert "To change it" not in prompt and "set_symbol_settings" not in prompt

    def test_a_class_row_in_a_scope(self, admin_client: TestClient, session: Session) -> None:
        world = _world(session)
        request = _ask(
            admin_client,
            {"kind": "allocation", "view": "mix", "group": "retirement", "asset_class": "crypto"},
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == "Crypto · 200.00 · Asset mix · Retirement accounts"
        prompt = request["prompt"]
        assert '"holdings": 1' in prompt and '"share": "13.3%"' in prompt
        account = session.get(Account, world.deferred)
        assert account is not None
        one = _ask(
            admin_client,
            {"kind": "allocation", "view": "mix", "account_id": str(world.deferred)},
        )["anchors"][0]
        assert one["label"] == f"Asset mix · {account.path}"
        # A class the mix does not have.
        _ask(
            admin_client,
            {"kind": "allocation", "view": "mix", "group": "other", "asset_class": "bonds"},
            status=201,
        )
        missing = _ask(
            admin_client,
            {"kind": "allocation", "view": "mix", "group": "brokerage", "asset_class": "crypto"},
            status=422,
        )
        assert "that class is not in this mix" in missing["detail"]

    def test_where_each_class_sits(self, admin_client: TestClient, session: Session) -> None:
        _world(session)
        request = _ask(admin_client, {"kind": "allocation", "view": "location"})
        (anchor,) = request["anchors"]
        assert anchor["label"] == "Where each class sits · By tax type · All investment accounts"
        prompt = request["prompt"]
        assert '"Tax-deferred": "1500.00"' in prompt
        by_group = _ask(
            admin_client,
            {
                "kind": "allocation",
                "view": "location",
                "location_by": "group",
                "asset_class": "us_stocks",
            },
        )
        assert by_group["anchors"][0]["label"] == (
            "US stocks · Where each class sits · By account group · All investment accounts"
        )
        # TDF's 54% of 1500 is 810, all of it in Retirement and Other.
        assert '"Brokerage": "1000.00"' in by_group["prompt"]
        assert '"Retirement": "540.00"' in by_group["prompt"]

    def test_what_is_unclassified_and_one_fund(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _world(session)
        whole = _ask(admin_client, {"kind": "allocation", "view": "unclassified"})
        assert whole["anchors"][0]["label"] == "Unclassified · 480.00 · All investment accounts"
        assert '"holdings": 2' in whole["prompt"]
        fund = _ask(
            admin_client,
            {"kind": "allocation", "view": "unclassified", "symbol": f" {PLAN_FUND} "},
        )
        (anchor,) = fund["anchors"]
        assert anchor["label"] == f"{PLAN_FUND} (unclassified) · 300.00 · All investment accounts"
        assert '"value": "300.00"' in fund["prompt"]
        # A fund that is classified, or not held there, is not unclassified.
        for symbol in ("TDF", "NOPE"):
            refused = _ask(
                admin_client,
                {"kind": "allocation", "view": "unclassified", "symbol": symbol},
                status=422,
            )
            assert f"{symbol} is not unclassified there" in refused["detail"]
        # A symbol names an unclassified fund only.
        _ask(admin_client, {"kind": "allocation", "view": "mix", "symbol": "QUNC"}, status=422)

    def test_a_change_request_names_set_symbol_settings_once(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _world(session)
        request = _ask(
            admin_client,
            {"kind": "allocation", "view": "unclassified", "symbol": "QUNC"},
            {"kind": "allocation", "view": "unclassified", "symbol": PLAN_FUND},
            mode="change",
        )
        prompt = request["prompt"]
        assert prompt.count("set_symbol_settings") == 1
        assert "adding up to exactly 100" in prompt
        assert "set cash to 0 instead of a negative figure" in prompt
        assert "List every change in your answer." in prompt
        # Funds it cannot classify never hide the ones after them.
        assert "next_offset" in prompt
        # A target is set only with the person's own shares (#1347, decision 373).
        assert prompt.count("set_target_mix") == 1
        assert "only with the shares the person gives" in prompt
        assert "never says what to buy or sell" in prompt

    def test_the_scope_and_day_are_checked(
        self, admin_client: TestClient, session: Session
    ) -> None:
        world = _world(session)
        future = (_ago(-1)).isoformat()
        refused = _ask(
            admin_client, {"kind": "allocation", "view": "mix", "as_of": future}, status=422
        )
        assert "as_of cannot be after today" in refused["detail"]
        _ask(
            admin_client,
            {
                "kind": "allocation",
                "view": "mix",
                "account_id": str(world.taxable),
                "group": "brokerage",
            },
            status=422,
        )
        # Every view says a past day's holdings are counted with today's mixes.
        for view in ("mix", "location", "unclassified"):
            past = _ask(
                admin_client, {"kind": "allocation", "view": view, "as_of": _ago(5).isoformat()}
            )
            assert f'"as_of": "{_ago(5).isoformat()}"' in past["prompt"]
            assert '"mixes": "today\'s mixes applied to past holdings"' in past["prompt"], view

    def test_a_field_belongs_to_its_view(self, admin_client: TestClient, session: Session) -> None:
        _world(session)
        for anchor, words in (
            ({"view": "unclassified", "asset_class": "bonds"}, "asset_class"),
            ({"view": "mix", "location_by": "group"}, "location_by"),
            ({"view": "location", "symbol": "QUNC"}, "symbol"),
        ):
            refused = _ask(admin_client, {"kind": "allocation", **anchor}, status=422)
            assert words in refused["detail"], anchor

    def test_a_mix_set_in_the_request_is_read_again(self, session: Session) -> None:
        from purser.agent_ui import kinds
        from purser.agent_ui.schemas import AllocationAnchor

        _world(session)
        anchor = AllocationAnchor(kind="allocation", view="unclassified")
        before = kinds.snapshot(session, anchor, 1)["_facts"]
        _mix(session, "QUNC", bonds="100")
        after = kinds.snapshot(session, anchor, 2)["_facts"]
        assert (before["holdings"], after["holdings"]) == (2, 1)


def _twenty_unclassified(session: Session) -> list[str]:
    account = _brokerage(session, "Plan", group="retirement", tax="tax_deferred")
    symbols = [f"QF{n:02d}" for n in range(20)]
    for n, symbol in enumerate(symbols):
        _feed(session, account, _ago(1), symbol, str(100 + n))
    session.commit()
    return symbols


def _statements(client: TestClient, anchors: list[dict[str, Any]]) -> int:
    engine = db.get_engine()
    seen = [0]

    def count(*_args: object) -> None:
        seen[0] += 1

    event.listen(engine, "before_cursor_execute", count)
    try:
        _ask(client, *anchors, mode="change")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    return seen[0]


def test_twenty_anchors_read_the_mix_once(
    admin_client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    symbols = _twenty_unclassified(session)
    anchors = [{"kind": "allocation", "view": "unclassified", "symbol": s} for s in symbols]
    passes = [0]
    read = allocation.mix

    def counted(*args: Any, **kwargs: Any) -> allocation.AssetMix:
        passes[0] += 1
        return read(*args, **kwargs)

    # A first request refreshes the session's last use (at most once a
    # minute, #1434); the two measured after it write none.
    _statements(admin_client, anchors[:1])
    one = _statements(admin_client, anchors[:1])
    twenty = _statements(admin_client, anchors)
    assert one == twenty
    monkeypatch.setattr(allocation, "mix", counted)
    _ask(admin_client, *anchors, mode="change")
    assert passes[0] == 1
    # Another scope or day is its own read.
    _ask(
        admin_client,
        anchors[0],
        {"kind": "allocation", "view": "mix", "group": "retirement"},
        {"kind": "allocation", "view": "mix", "as_of": _ago(1).isoformat()},
    )
    assert passes[0] == 4


class TestAssetMixChart:
    def test_the_chart_is_the_servers_history(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _world(session)
        history = admin_client.get(
            "/investments/allocation/history", params={"period": "1m"}
        ).json()
        request = _ask(
            admin_client,
            {"kind": "chart", "chart": "asset_mix", "range": "1m", "series": ["US stocks"]},
        )
        (anchor,) = request["anchors"]
        dates = f"{history['period']['start']} to {history['period']['end']}"
        assert anchor["label"] == f"Asset mix over time · All investment accounts · {dates}"
        prompt = request["prompt"]
        assert '"mixes": "today\'s mixes applied to past holdings"' in prompt
        assert '"US stocks": "' in prompt
        assert "Start with: asset_mix, read_series\n" in prompt

    def test_a_scope_and_custom_dates(self, admin_client: TestClient, session: Session) -> None:
        world: World = _world(session)
        start, end = _ago(20).isoformat(), _ago(1).isoformat()
        request = _ask(
            admin_client,
            {
                "kind": "chart",
                "chart": "asset_mix",
                "account_id": str(world.free),
                "range": {"start": start, "end": end},
            },
        )
        account = session.get(Account, world.free)
        assert account is not None
        assert account.path in request["anchors"][0]["label"]
        for wrong in ({"range": "2w"}, {"range": "1y", "mode": "growth"}):
            _ask(admin_client, {"kind": "chart", "chart": "asset_mix", **wrong}, status=422)


class TestTarget:
    """The scope's target and each class's drift are facts of a mix pick
    (#1347, decision 373): the service's, read again at send time."""

    def test_a_mix_pick_carries_the_target_and_each_drift(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _world(session)
        allocation.set_target(session, mix={"us_stocks": D(60), "bonds": D(40)}, token=None)
        session.commit()
        prompt = _ask(admin_client, {"kind": "allocation", "view": "mix"})["prompt"]
        assert '"target_mix": "US stocks 60%, Bonds 40% (set by you)"' in prompt
        assert '"drift": "Drift is the share less the target, in points and in dollars"' in prompt
        # US stocks 1810 of 3680 is 49.2%; 60% of 3680 is 2208.
        assert (
            '{"class": "US stocks", "drift_points": "-10.8", "drift_value": "-398.00", '
            '"share": "49.2%", "target": "60.0%", "value": "1810.00"}'
        ) in prompt
        # Unclassified has no target.
        assert '{"class": "Unclassified", "share": "13.0%", "value": "480.00"}' in prompt

    def test_a_class_row_carries_its_own(self, admin_client: TestClient, session: Session) -> None:
        _world(session)
        allocation.set_target(session, mix={"us_stocks": D(60), "bonds": D(40)}, token=None)
        session.commit()
        prompt = _ask(admin_client, {"kind": "allocation", "view": "mix", "asset_class": "bonds"})[
            "prompt"
        ]
        assert '"target": "40.0%"' in prompt
        assert '"target_mix": "US stocks 60%, Bonds 40% (set by you)"' in prompt
        assert '"drift_points": "-36.3"' in prompt
        assert '"drift_value": "-1337.00"' in prompt

    def test_a_past_day_has_no_target(self, admin_client: TestClient, session: Session) -> None:
        _world(session)
        allocation.set_target(session, mix={"us_stocks": D(60), "bonds": D(40)}, token=None)
        session.commit()
        prompt = _ask(
            admin_client, {"kind": "allocation", "view": "mix", "as_of": _ago(1).isoformat()}
        )["prompt"]
        assert '"target' not in prompt and "drift" not in prompt

    def test_no_target_no_drift(self, admin_client: TestClient, session: Session) -> None:
        _world(session)
        allocation.set_target(session, group="retirement", mix={"bonds": D(100)}, token=None)
        session.commit()
        prompt = _ask(admin_client, {"kind": "allocation", "view": "mix"})["prompt"]
        assert '"target' not in prompt and "drift" not in prompt


def test_starting_questions_for_allocation(admin_client: TestClient) -> None:
    body = admin_client.get(f"{QUEUE}/questions").json()
    assert body["allocation"]["question"] == [
        "How has my mix changed over the last five years?",
        "What is inside the unclassified part?",
        "Which holdings would I change to get to 70% stocks?",
        "How far is my mix from my target?",
    ]
    assert body["allocation"]["change"] == [
        "Classify my unclassified holdings.",
        "Set my target mix to the shares I give you.",
    ]
    assert body["allocation.unclassified"] == {
        "question": ["What is inside the unclassified part?"],
        "change": ["Classify these from each fund's fact sheet."],
    }
    assert body["chart.asset_mix"] == {
        "question": ["How has my mix changed over the last five years?"],
        "change": [],
    }
    # The classify request is the button's words, not every multi-item request's.
    assert "Classify these from each fund's fact sheet." not in body["many"]["change"]
