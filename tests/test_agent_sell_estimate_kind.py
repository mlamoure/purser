"""Ask your agent about "What if I sell" (#1347 PR B, decisions 331 and
371): the ``sell_estimate`` kind. Its anchor names the scenario (a position,
shares, a method or the lots named), never a figure: Purser estimates again
when the request is sent. Question mode only: the kind names no write tool.
A lot's single amounts and plan are withheld as the estimate read withholds
them; its totals are aggregates. Synthetic data only."""

import json
import re
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.agent_ui import kinds, prompts
from purser.holdings.service import AllocationRequest
from purser.models import Account, Position
from tests.conftest import today
from tests.test_agent_requests import QUEUE, token
from tests.test_agent_tax_kinds import _rows
from tests.test_sell_estimate import _ids, _two_lots, _unallocated_buy
from tests.test_tax_sales import _sell
from tests.test_tax_unsold import _priced


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _ask(client: TestClient, *anchors: dict[str, Any], status: int = 201) -> dict[str, Any]:
    response = client.post(
        QUEUE,
        json={
            "mode": "question",
            "text": "What would this sale mean for me?",
            "anchors": list(anchors),
            "view": {"route": "/investments", "filters": {"tab": "tax"}},
        },
    )
    assert response.status_code == status, response.text
    return response.json()


def _contexts(prompt: str) -> list[dict[str, Any]]:
    return [
        json.loads(found)
        for found in re.findall(r"Context: <<untrusted:\w+>>(.*?)<</untrusted:\w+>>", prompt)
    ]


def _estimate(position: Position, **over: Any) -> dict[str, Any]:
    return {"kind": "sell_estimate", "position_id": str(position.id), "quantity": "15", **over}


def _world(session: Session) -> tuple[Account, str, Position]:
    account, symbol, position = _two_lots(session)
    session.commit()
    return account, symbol, position


class TestResolver:
    def test_the_estimate_is_made_again_when_the_request_is_sent(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account, symbol, position = _world(session)
        # The close moves behind the dialog: the agent gets today's figures.
        _priced(session, symbol, "40")
        session.commit()
        request = _ask(admin_client, _estimate(position, method="fifo", label="$9.99"))
        (anchor,) = request["anchors"]
        assert anchor["label"] == f"What if I sell 15 {symbol} · First bought · Index Brokerage"
        prompt = request["prompt"]
        (facts,) = _contexts(prompt)
        assert facts["account"] == account.path and facts["symbol"] == symbol
        assert facts["method"] == "fifo" and facts["shares"] == "15"
        assert facts["proceeds"] == "600.00" and facts["gain"] == "400.00"
        assert facts["long_term_gain"] == "300.00" and facts["short_term_gain"] == "100.00"
        assert [lot["term"] for lot in facts["lots"]] == ["long", "short"]
        assert facts["lots"][1]["long_from"] and facts["lots"][0]["plan"] == "Plan A"
        assert "records nothing" in facts["note"]
        assert "$9.99" not in prompt
        assert "Start with: sell_estimate, list_lots, tax_summary, realized_gains" in prompt
        assert "Purser estimates no tax" in prompt
        assert "To change it" not in prompt

    def test_lots_named_and_shares_outside_every_lot(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account, symbol, position = _two_lots(session)
        _unallocated_buy(session, account, symbol, "4", 3)
        ids = _ids(session, position)
        session.commit()
        request = _ask(
            admin_client,
            _estimate(
                position,
                quantity="5",
                lots=[
                    {"lot_id": str(ids["A"]), "quantity": "2"},
                    {"lot_id": "unallocated", "quantity": "3"},
                ],
            ),
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == f"What if I sell 5 {symbol} · Lots named · Index Brokerage"
        (facts,) = _contexts(request["prompt"])
        assert facts["method"] == "specific" and facts["not_in_lot"] == "4"
        assert facts["unallocated"] == {"shares": "3", "proceeds": "90.00"}
        assert len(facts["lots"]) == 1

    def test_a_refusal_is_a_fact_and_the_request_still_goes(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _account, symbol, position = _world(session)
        request = _ask(admin_client, _estimate(position, quantity="99", method="fifo"))
        (facts,) = _contexts(request["prompt"])
        assert facts["symbol"] == symbol
        assert "holds 20" in facts["estimate"] and "proceeds" not in facts

    def test_an_unknown_position_is_refused(self, admin_client: TestClient) -> None:
        import uuid

        _ask(
            admin_client,
            {"kind": "sell_estimate", "position_id": str(uuid.uuid4()), "quantity": "1"},
            status=422,
        )

    def test_method_and_lots_together_are_refused(self, admin_client: TestClient) -> None:
        import uuid

        _ask(
            admin_client,
            {
                "kind": "sell_estimate",
                "position_id": str(uuid.uuid4()),
                "quantity": "1",
                "method": "fifo",
                "lots": [{"lot_id": "unallocated", "quantity": "1"}],
            },
            status=422,
        )

    def test_many_lots_are_listed_up_to_twelve(self, session: Session) -> None:
        from purser.agent_ui.schemas import SellEstimateAnchor
        from tests.test_lots_service import _apply, _capture, _lot
        from tests.test_tax_unsold import _manual, _symbol

        account = _manual(session)
        symbol = _symbol()
        _priced(session, symbol, "30")
        rows = [_lot(f"R{i}", "1", today().replace(year=today().year - 2), "10") for i in range(15)]
        _apply(session, _capture(account, symbol, rows))
        position = session.query(Position).filter_by(account_id=account.id).one()
        facts = kinds.KINDS["sell_estimate"].resolve(
            session,
            SellEstimateAnchor(
                kind="sell_estimate", position_id=position.id, quantity="15", method="fifo"
            ),
        )
        assert len(facts["lots"]) == 12 and facts["lots_omitted"] == 3
        assert facts["long_term_gain"] == "300.00"


class TestWithholding:
    def test_sale_and_estimate_labels_keep_fractional_shares(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account, symbol, position = _world(session)
        ledger.update_account(
            session, account_id=account.id, name="Index Brokerage $970.41", actor_token_id=None
        )
        sold_on = today()
        _sell(
            session,
            account,
            symbol,
            sold_on,
            "5.25",
            "30",
            allocation=AllocationRequest(method="fifo"),
        )
        session.commit()
        (sale,) = _rows(admin_client, account, sold_on.year)
        request = _ask(
            admin_client,
            {"kind": "sale", "disposition_id": sale["disposition_id"]},
            _estimate(position, method="fifo", quantity="12.25"),
        )
        assert request["anchors"][0]["label"] == (
            f"5.25 {symbol} sold {sold_on} · 105.00 · {account.path}"
        )
        assert request["anchors"][1]["label"].endswith("Index Brokerage $970.41")

        reader, _ = token(admin_client, "read")
        options = {"headers": reader, "params": {"withhold": "amount"}}
        response = admin_client.get(f"{QUEUE}/{request['id']}", **options)
        assert response.is_success, response.text
        thread = response.json()
        sale_anchor, estimate_anchor = thread["anchors"]
        assert (sale_anchor["label"], estimate_anchor["label"]) == (
            f"5.25 {symbol} sold {sold_on} · {account.path}",
            f"What if I sell 12.25 {symbol} · First bought · Index Brokerage [withheld]",
        )
        sold, estimate = _contexts(thread["prompt"])
        assert (sold["shares"], estimate["shares"]) == ("5.25", "12.25")
        amounts = {"cost_basis", "proceeds", "gain"}
        assert not amounts & sold.keys()
        assert estimate["lots"] and all(not amounts & lot.keys() for lot in estimate["lots"])
        assert "970.41" not in thread["prompt"]
        (listed,) = admin_client.get(QUEUE, **options).json()
        assert listed["subject"] == sale_anchor["label"]

    def test_a_lots_amounts_and_plan_are_withheld_and_totals_stay(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _account, _symbol, position = _world(session)
        request = _ask(admin_client, _estimate(position, method="fifo"))
        reader, _ = token(admin_client, "read")
        claimed = admin_client.post(
            f"{QUEUE}/{request['id']}/claim?withhold=amount,description", headers=reader
        )
        assert claimed.status_code == 200, claimed.text
        (facts,) = _contexts(claimed.json()["prompt"])
        for lot in facts["lots"]:
            assert not {"cost_basis", "proceeds", "gain", "plan"} & set(lot), lot
            assert lot["shares"] and lot["term"]
        assert facts["gain"] == "250.00" and facts["long_term_gain"] == "200.00"


def test_question_mode_only_and_its_starting_questions() -> None:
    assert kinds.KINDS["sell_estimate"].changes == ()
    assert kinds.KINDS["sell_estimate"].tools == (
        "sell_estimate",
        "list_lots",
        "tax_summary",
        "realized_gains",
    )
    questions = prompts.starting_questions()["sell_estimate"]
    assert questions.question == [
        "Why is part of this gain short-term?",
        "How would selling by highest cost compare?",
        "When would these lots be long-term?",
    ]
    assert questions.change == []
    assert "sell_estimate" in kinds._PAGE_TOOLS["/investments"]
