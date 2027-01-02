"""Ask your agent on holdings and lots (#1341 step 2c, decisions 283 and
331): the ``holding`` and ``lot`` kinds, several items in one request,
their starting questions, reference chips and row pins, against a synthetic
ledger. The holding and the lot are read again when the request is sent,
never taken from what the page showed."""

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import service
from purser.models import Account
from tests.conftest import today
from tests.test_agent_requests import QUEUE, claim, token
from tests.test_investment_performance import _ago, _provider_closes, _tiingo
from tests.test_lots_feed import _account as feed_account
from tests.test_lots_feed import _capture as feed_capture
from tests.test_lots_feed import _lot as feed_lot
from tests.test_lots_feed import _symbol as feed_symbol
from tests.test_lots_feed_reads import _set as feed_set
from tests.test_performance_flows import _account, _close, _flat, _position, _transfer

D = Decimal


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _buy(session: Session, position: UUID, quantity: str, price: str, ago: int, **lot: Any) -> None:
    service.record_event(
        session,
        position_id=position,
        kind="buy",
        occurred_on=_ago(ago),
        quantity=D(quantity),
        price=D(price),
        funded_from="cash",
        lot=service.LotSpec(**lot),
        token=None,
    )


def _holdings(session: Session) -> tuple[Account, Account, UUID]:
    """Two hand-tracked accounts: A holds 10 QHOLD in a lot bought 100 days
    ago at 100 (named "Example plan"); B, a tax-deferred account, holds 4
    QHOLD in a lot bought 50 days ago at 100. QHOLD closes at 110."""
    checking = _account(session, "Checking", "checking")
    _flat(session, checking, "income.salary", "50000", _ago(200))
    _close(session, "QHOLD", "100", _ago(120))
    a = _account(session, "A")
    b = _account(session, "B")
    ledger.update_account(
        session, account_id=b.id, tax_treatment="tax_deferred", actor_token_id=None
    )
    _transfer(session, checking, a, "5000", _ago(150))
    _transfer(session, checking, b, "5000", _ago(150))
    position = _position(session, a, "QHOLD", "0", _ago(119))
    _buy(session, position, "10", "100", 100, plan="Example plan")
    other = _position(session, b, "QHOLD", "0", _ago(119))
    _buy(session, other, "4", "100", 50)
    _close(session, "QHOLD", "110", _ago(1))
    session.commit()
    return a, b, position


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
            "text": "Compare these two.",
            "anchors": list(anchors),
            "view": {
                "route": "/investments",
                "filters": {"tab": "holdings", "columns": "performance", "period": "1y"},
            },
        },
    )
    assert response.status_code == status, response.text
    return response.json()


def _lot_id(client: TestClient, position: UUID) -> str:
    lots = client.get(f"/positions/{position}/lots").json()["lots"]
    return str(lots[0]["id"])


class TestHolding:
    def test_the_agent_gets_the_servers_holding_not_the_pages(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b, _position_id = _holdings(session)
        page = admin_client.get("/holdings/portfolio", params={"account": str(a.id)}).json()
        (line,) = page["accounts"][0]["lines"]
        assert D(line["market_value"]) == D(1100)
        # A newer close lands after the page read: the page's row is stale.
        _close(session, "QHOLD", "120", _ago(0))
        session.commit()
        request = _ask(
            admin_client,
            {
                "kind": "holding",
                "account_id": str(a.id),
                "symbol": "QHOLD",
                "columns": "simple",
                "label": "QHOLD · $1,100.00",
            },
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == f"QHOLD in {a.path} · 1200.00"
        prompt = request["prompt"]
        assert '"value": "1200.00"' in prompt
        assert '"cost_basis": "1000.00"' in prompt
        assert '"unrealized_gain": "200.00"' in prompt
        assert '"shares": "10"' in prompt
        assert '"columns": "simple"' in prompt
        assert "$1,100.00" not in prompt
        assert (
            "Start with: list_holdings, list_lots, investment_performance, realized_gains, "
            "list_awards" in prompt
        )
        # A question carries no instructions to change anything.
        assert "To change it" not in prompt and "record_sale" not in prompt
        change = _ask(
            admin_client,
            {"kind": "holding", "account_id": str(a.id), "symbol": "QHOLD"},
            mode="change",
        )["prompt"]
        assert "(upsert_lots)" in change and "List every change in your answer." in change

    def test_across_the_accounts_and_a_tax_type(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _holdings(session)
        request = _ask(
            admin_client,
            {"kind": "holding", "symbol": "qhold"},
            {"kind": "holding", "symbol": "QHOLD", "tax_treatment": "tax_deferred"},
        )
        everywhere, deferred = request["anchors"]
        assert everywhere["label"] == "QHOLD in All investment accounts · 1540.00"
        assert deferred["label"] == "QHOLD in Tax-deferred accounts · 440.00"
        assert '"accounts": 2' in request["prompt"]
        # The second block points back at the tools the first named.
        assert request["prompt"].count("Start with: list_holdings") == 1
        assert "Start with: See the tools named above." in request["prompt"]

    def test_a_tax_type_within_an_account_group(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _a, b, _position_id = _holdings(session)
        ledger.update_account(
            session, account_id=b.id, investment_group="retirement", actor_token_id=None
        )
        session.commit()
        # The Investments page scoped to Retirement, grouped by tax type.
        request = _ask(
            admin_client,
            {
                "kind": "holding",
                "symbol": "QHOLD",
                "group": "retirement",
                "tax_treatment": "tax_deferred",
            },
        )
        assert request["anchors"][0]["label"] == (
            "QHOLD in Tax-deferred Retirement accounts · 440.00"
        )
        assert '"accounts": 1' in request["prompt"]

    def test_a_sold_out_or_award_only_holding_has_no_line(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b, position = _holdings(session)
        service.record_event(
            session,
            position_id=position,
            kind="sell",
            occurred_on=_ago(5),
            quantity=D(10),
            price=D(110),
            allocation=service.AllocationRequest(method="fifo"),
            token=None,
        )
        session.commit()
        lines = admin_client.get("/holdings/portfolio", params={"account": str(a.id)}).json()
        assert [line["symbol"] for line in lines["accounts"][0]["lines"]] == []
        sold = {"kind": "holding", "account_id": str(a.id), "symbol": "QHOLD"}
        assert "QHOLD is not held there" in _ask(admin_client, sold, status=422)["detail"]
        # An award with nothing vested yet: unvested units, no line either.
        capture = {
            "as_of": _ago(3).isoformat(),
            "captured_at": f"{_ago(3).isoformat()}T12:00:00+00:00",
            "completeness": "complete",
            "awards": [
                {
                    "symbol": "QAWARD",
                    "grant_ref": "Example grant",
                    "granted_on": _ago(30).isoformat(),
                    "granted_quantity": "20",
                    "schedule": [{"vest_date": _ago(-30).isoformat(), "quantity": "20"}],
                }
            ],
        }
        path = f"/accounts/{a.id}/award-captures"
        preview = admin_client.post(path, json=capture)
        assert preview.is_success, preview.text
        applied = admin_client.post(
            path, json={**capture, "dry_run": False, "expect_hash": preview.json()["plan_hash"]}
        )
        assert applied.is_success, applied.text
        summary = admin_client.get(f"/accounts/{a.id}/holdings/summary").json()
        assert [u["symbol"] for u in summary["unvested"]] == ["QAWARD"]
        assert all(line["symbol"] != "QAWARD" for line in summary["lines"])
        award = {"kind": "holding", "account_id": str(a.id), "symbol": "QAWARD"}
        assert "QAWARD is not held there" in _ask(admin_client, award, status=422)["detail"]

    def test_the_performance_columns_figures(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b, _position_id = _holdings(session)
        page = admin_client.get(
            "/holdings/portfolio",
            params={"account": str(a.id), "group_by": "holding", "period": "1y"},
        ).json()
        (holding,) = page["sections"][0]["holdings"]
        request = _ask(
            admin_client,
            {
                "kind": "holding",
                "account_id": str(a.id),
                "symbol": "QHOLD",
                "period": "1y",
                "benchmark": [],
                "columns": "performance",
            },
        )
        prompt = request["prompt"]
        assert f'"gain": "{D(holding["performance"]["gain"]):.2f}"' in prompt
        assert f'"your_return": "{holding["performance"]["return"]["value"]}%' in prompt
        assert '"compared_with"' not in prompt

    def test_as_of_a_past_day(self, admin_client: TestClient, session: Session) -> None:
        a, _b, _position_id = _holdings(session)
        day = _ago(60).isoformat()
        request = _ask(
            admin_client,
            {"kind": "holding", "account_id": str(a.id), "symbol": "QHOLD", "as_of": day},
        )
        assert request["anchors"][0]["label"] == f"QHOLD in {a.path} · 1000.00"
        assert f'"as_of": "{day}"' in request["prompt"]

    @pytest.mark.parametrize(
        ("anchor", "message"),
        [
            ({"symbol": "QNONE"}, "QNONE is not held there"),
            ({"symbol": "QHOLD", "group": "brokerage", "account_id": "A"}, "its own scope"),
            ({"symbol": "QHOLD", "as_of": "2999-01-01"}, "as_of cannot be after today"),
            ({"symbol": "QHOLD", "account_id": "CHECKING"}, "holds no investments"),
        ],
    )
    def test_bad_holdings_are_refused(
        self,
        admin_client: TestClient,
        session: Session,
        anchor: dict[str, Any],
        message: str,
    ) -> None:
        a, _b, _position_id = _holdings(session)
        if anchor.get("account_id") == "A":
            anchor = {**anchor, "account_id": str(a.id)}
        if anchor.get("account_id") == "CHECKING":
            checking = _account(session, "Spare", "checking")
            session.commit()
            anchor = {**anchor, "account_id": str(checking.id)}
        response = _ask(admin_client, {"kind": "holding", **anchor}, status=422)
        assert message in response["detail"]

    def test_a_custom_column_set_is_said_as_custom(
        self, admin_client: TestClient, session: Session
    ) -> None:
        """A set the person built (#1347, decision 372) is picked as
        ``custom``: its columns are the browser's own, and the holding's
        facts are the same whatever columns are shown."""
        a, _b, _position_id = _holdings(session)
        request = _ask(
            admin_client,
            {"kind": "holding", "account_id": str(a.id), "symbol": "QHOLD", "columns": "custom"},
        )
        prompt = request["prompt"]
        assert '"columns": "custom"' in prompt
        assert '"value": "1100.00"' in prompt

    @pytest.mark.parametrize(
        "anchor",
        [
            {},
            {"symbol": "QHOLD", "columns": "fancy"},
            {"symbol": "QHOLD", "columns": "Custom"},
            {"symbol": "QHOLD", "period": "2w"},
            {"symbol": "QHOLD", "benchmark": ["QA", "QB"]},
            {"symbol": "QHOLD", "value": "1100.00"},
        ],
    )
    def test_malformed_holdings_are_refused(
        self, admin_client: TestClient, anchor: dict[str, Any]
    ) -> None:
        _ask(admin_client, {"kind": "holding", **anchor}, status=422)


class TestLot:
    def test_a_lot_is_read_again_and_its_amounts_withheld(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _tiingo(admin_client)
        a, _b, position = _holdings(session)
        _provider_closes(session, "QHOLD", 110, daily="1.001", close="110")
        _provider_closes(session, "QBENCH", 110)
        session.commit()
        lot_id = _lot_id(admin_client, position)
        request = _ask(
            admin_client,
            {
                "kind": "lot",
                "account_id": str(a.id),
                "symbol": "QHOLD",
                "lot_id": lot_id,
                "label": "Lot · $9.99",
            },
        )
        (anchor,) = request["anchors"]
        acquired = _ago(100).isoformat()
        assert anchor["label"] == f"QHOLD lot of {acquired} · 1100.00"
        prompt = request["prompt"]
        assert '"cost_basis": "1000.00"' in prompt and '"term": "short"' in prompt
        assert '"plan": "Example plan"' in prompt
        assert '"compared_with": ["QBENCH"]' in prompt
        assert '"total_return": "' in prompt
        assert "$9.99" not in prompt
        assert "Start with: list_lots, investment_performance, realized_gains" in prompt
        assert "(void_lot)" not in prompt  # a question

        reader, _ = token(admin_client, "read")
        withheld = admin_client.post(
            f"{QUEUE}/{request['id']}/claim?withhold=amount&withhold=description",
            headers=reader,
        )
        assert withheld.status_code == 200, withheld.text
        body = withheld.json()
        assert body["anchors"][0]["label"] == f"QHOLD lot of {acquired}"
        for hidden in ("1000.00", "1100.00", "total_return", "Example plan"):
            assert hidden not in body["prompt"]
        assert '"shares": "10"' in body["prompt"]

    def test_the_shares_not_in_a_lot(self, admin_client: TestClient, session: Session) -> None:
        a, _b, position = _holdings(session)
        # A share count set without a lot (a transfer in no lot list names).
        service.record_event(
            session,
            position_id=position,
            kind="set_quantity",
            occurred_on=_ago(10),
            quantity=D(13),
            token=None,
        )
        session.commit()
        summary = admin_client.get(f"/positions/{position}/lots").json()["summary"]
        assert D(summary["unallocated_quantity"]) == D(3)
        request = _ask(admin_client, {"kind": "lot", "account_id": str(a.id), "symbol": "QHOLD"})
        assert request["anchors"][0]["label"] == "QHOLD not in a lot · 330.00"
        assert '"shares": "3"' in request["prompt"]
        # The lots read does not withhold the value of the shares in no lot
        # (`unallocated_value`), so neither does the request.
        reader, _ = token(admin_client, "read")
        claimed = admin_client.post(
            f"{QUEUE}/{request['id']}/claim?withhold=amount", headers=reader
        ).json()
        assert claimed["anchors"][0]["label"] == "QHOLD not in a lot · 330.00"

    def test_lots_beyond_the_feed_count(self, admin_client: TestClient, session: Session) -> None:
        """On an account whose holdings come from the feed, the shares the
        lots hold beyond the feed's count are the holding's lots to ask
        about (#1324): a sale whose closed lots are not captured yet."""
        account = feed_account(session)
        symbol = feed_symbol()
        feed_set(session, account, today() - timedelta(days=10), {symbol: ("100", "700")})
        feed_capture(
            session,
            account,
            symbol,
            [feed_lot(today() - timedelta(days=400), "100")],
            as_of=today() - timedelta(days=9),
        )
        feed_set(session, account, today() - timedelta(days=2), {symbol: ("70", "490")})
        session.commit()
        request = _ask(
            admin_client, {"kind": "lot", "account_id": str(account.id), "symbol": symbol}
        )
        assert request["anchors"][0]["label"] == f"{symbol} lots beyond the count"
        assert '"shares": "30"' in request["prompt"] and '"count": "70"' in request["prompt"]
        assert '"count_source": "feed"' in request["prompt"]

    @pytest.mark.parametrize(
        ("anchor", "message"),
        [
            ({}, "every share of QHOLD is in a lot"),
            ({"symbol": "QNONE"}, "holds no QNONE position"),
            ({"lot_id": "OTHER"}, "lot not found in that account"),
            ({"lot_id": "MINE", "symbol": "QELSE"}, "that lot is not a QELSE lot"),
            ({"lot_id": "00000000-0000-4000-8000-000000000009"}, "lot not found"),
        ],
    )
    def test_bad_lots_are_refused(
        self,
        admin_client: TestClient,
        session: Session,
        anchor: dict[str, Any],
        message: str,
    ) -> None:
        a, b, position = _holdings(session)
        if anchor.get("lot_id") == "MINE":
            anchor = {**anchor, "lot_id": _lot_id(admin_client, position)}
        if anchor.get("lot_id") == "OTHER":
            # B's lot, asked about as A's.
            other = service.position_states(session, b, stale_days=5)[0].position.id
            anchor = {**anchor, "lot_id": _lot_id(admin_client, other)}
        lot = {"kind": "lot", "account_id": str(a.id), "symbol": "QHOLD", **anchor}
        response = _ask(admin_client, lot, status=422)
        assert message in response["detail"]


def test_several_kinds_in_one_request(admin_client: TestClient, session: Session) -> None:
    a, b, position = _holdings(session)
    request = _ask(
        admin_client,
        {"kind": "holding", "account_id": str(a.id), "symbol": "QHOLD"},
        {"kind": "holding", "account_id": str(b.id), "symbol": "QHOLD"},
        {
            "kind": "lot",
            "account_id": str(a.id),
            "symbol": "QHOLD",
            "lot_id": _lot_id(admin_client, position),
        },
        {"kind": "figure", "figure": "your_gain", "period": "1y"},
        mode="change",
    )
    assert [anchor["kind"] for anchor in request["anchors"]] == [
        "holding",
        "holding",
        "lot",
        "figure",
    ]
    prompt = request["prompt"]
    assert prompt.count("- Holding: ") == 2 and prompt.count("- Lot: ") == 1
    assert "Mode: CHANGE." in prompt
    # Each kind's write tools once, under its first block.
    assert prompt.count("(update_account)") == 1 and prompt.count("(void_lot)") == 1
    listed = admin_client.get(QUEUE).json()
    assert next(item for item in listed if item["id"] == request["id"])["kinds"] == [
        "holding",
        "lot",
        "figure",
    ]


def test_starting_questions_for_holdings_lots_and_charts(admin_client: TestClient) -> None:
    body = admin_client.get(f"{QUEUE}/questions").json()
    assert body["holding"]["question"][0] == "Why did this move over the period?"
    assert body["holding"]["change"][0] == "Bring this holding's lots up to date from my broker."
    assert body["lot"]["question"][0] == "When does this lot turn long-term?"
    assert body["lot.not_in_a_lot"]["change"] == ["Add the missing lots from my broker's records."]
    assert body["lot.over_count"]["question"] == ["Which sale took these shares?"]
    # Every chart has its questions; the investment chart its own.
    assert body["chart"]["question"][0] == "What drove the change over this period?"
    assert "growth" in body["chart.investment_performance"]["question"][1]
    # Several items in one request have their own.
    assert body["many"] == {
        "question": ["Compare these.", "Which did better over the period, and why?"],
        "change": [],
    }


def test_answers_cite_holdings_and_lots(admin_client: TestClient, session: Session) -> None:
    a, _b, position = _holdings(session)
    lot_id = _lot_id(admin_client, position)
    request = _ask(
        admin_client,
        {"kind": "lot", "account_id": str(a.id), "symbol": "QHOLD", "lot_id": lot_id},
        mode="change",
    )
    writer, _ = token(admin_client, "read", "write")
    held = claim(admin_client, request["id"], writer)
    renamed = admin_client.patch(f"/lots/{lot_id}", headers=writer, json={"plan": "Example"})
    assert renamed.is_success, renamed.text
    answered = admin_client.post(
        f"{QUEUE}/{request['id']}/answer",
        headers=writer,
        json={
            "claim_id": held["claim_id"],
            "text": "Renamed the lot.",
            "changes": [{"kind": "lot", "id": lot_id, "note": "Renamed."}],
            "refs": [{"kind": "lot", "id": lot_id}, {"kind": "holding", "id": str(position)}],
        },
    )
    assert answered.is_success, answered.text
    assert answered.json()["dropped_refs"] == []
    path = f"{QUEUE}/{request['id']}"
    thread = admin_client.get(path).json()
    assert [ref["label"] for ref in thread["entries"][-1]["refs"]] == ["QHOLD"]
    agent_thread = admin_client.get(path, headers=writer).json()
    assert [ref["label"] for ref in agent_thread["entries"][-1]["refs"]] == [
        f"QHOLD lot of {_ago(100)}",
        "QHOLD",
    ]
    changes = admin_client.get(f"{QUEUE}/{request['id']}/changes").json()
    assert changes["reported"][0]["label"] == f"QHOLD lot of {_ago(100)}"
    # The rename is in Purser's record and in the agent's own list.
    assert {"kind": "lot", "id": lot_id} not in changes["unreported"]
    assert any(record["entity_type"] == "lot" for record in changes["record"])


def test_holding_threads_pin_their_rows(admin_client: TestClient, session: Session) -> None:
    a, _b, _position_id = _holdings(session)
    one = _ask(admin_client, {"kind": "holding", "account_id": str(a.id), "symbol": "QHOLD"})
    across = _ask(admin_client, {"kind": "holding", "symbol": "QHOLD"})
    _ask(admin_client, {"kind": "figure", "figure": "your_gain", "period": "1y"})
    pins = admin_client.get(QUEUE, params={"for_pins": True}).json()
    assert {item["id"]: item["holdings"] for item in pins} == {
        across["id"]: [{"account_id": None, "symbol": "QHOLD"}],
        one["id"]: [{"account_id": str(a.id), "symbol": "QHOLD"}],
    }
    # An agent's list carries no pins.
    reader, _ = token(admin_client, "read")
    listed = admin_client.get(QUEUE, headers=reader).json()
    assert all("holdings" not in item for item in listed)
