"""Ask your agent on the Tax tab (#1346 PR D, decisions 331 and 369): the
``tax_summary`` kind (the whole tab, a tile, the turning-soon card, a
table's totals, one By holding row of Not sold yet) and the ``sale`` kind
(one row of Sold in <year>: an event's lot, the broker's closed lot, or a
sell with no live disposition). Every figure the agent is given is the tax
reads', read again when the request is sent, never what the page showed;
single amounts are withheld as the tax reads withhold them. Synthetic data
only."""

import json
import re
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db
from purser.agent_ui import kinds, prompts
from purser.holdings import lots, service
from purser.models import Account
from tests.conftest import now, today
from tests.test_agent_requests import QUEUE, token
from tests.test_lots_closed import _closed, _send
from tests.test_lots_closed import _setup as _feed_setup
from tests.test_lots_feed import D as DAY
from tests.test_tax_sales import _manual, _sell, _symbol, _two_lots
from tests.test_tax_summary import _world

D = Decimal


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _year() -> int:
    return today().year - 1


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
            "text": "What does this mean for me?",
            "anchors": list(anchors),
            "view": {"route": "/investments", "filters": {"tab": "tax", "year": str(_year())}},
        },
    )
    assert response.status_code == status, response.text
    return response.json()


def _contexts(prompt: str) -> list[dict[str, Any]]:
    """Each anchor's context as the prompt fences it."""
    return [
        json.loads(found)
        for found in re.findall(r"Context: <<untrusted:\w+>>(.*?)<</untrusted:\w+>>", prompt)
    ]


def _tax(**anchor: Any) -> dict[str, Any]:
    return {"kind": "tax_summary", **anchor}


class TestTaxSummary:
    def test_a_tile_is_read_again_when_the_request_is_sent(
        self, admin_client: TestClient, session: Session
    ) -> None:
        world = _world(session)
        broker: Account = world["broker"]
        session.commit()
        y = _year()
        page = admin_client.get("/investments/tax", params={"account": str(broker.id), "year": y})
        assert page.status_code == 200 and page.json()["sold"]["sales"] == 1
        # A second sale is recorded behind the page.
        (sold,) = _rows(admin_client, broker, y)
        _sell(session, broker, sold["symbol"], date(y, 6, 1), "2", "30")
        session.commit()
        request = _ask(
            admin_client,
            _tax(account_id=str(broker.id), year=y, part="sold", label="Sold · $9.99"),
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == f"Sold in {y} · 0.00 · {broker.path}"
        prompt = request["prompt"]
        (context,) = _contexts(prompt)
        assert context["sales"] == 2 and context["unknown_term_gain"] == "100.00"
        assert context["year"] == y and context["scope"] == broker.path
        assert "$9.99" not in prompt
        assert "Start with: tax_summary, list_lots, realized_gains, list_holdings" in prompt
        assert "Purser reports gains and terms, not tax owed" in prompt
        assert "To change it" not in prompt

    def test_each_tile_and_the_whole_tab(self, admin_client: TestClient, session: Session) -> None:
        world = _world(session)
        broker: Account = world["broker"]
        session.commit()
        y = _year()
        scope = {"account_id": str(broker.id), "year": y}
        whole, unsold, losses, income, soon = _contexts(
            _ask(
                admin_client,
                _tax(**scope),
                _tax(**scope, part="unsold"),
                _tax(**scope, part="losses"),
                _tax(**scope, part="income"),
                _tax(**scope, part="turning_long"),
            )["prompt"]
        )
        assert whole["name"] == f"Tax view for {y}"
        assert whole["sold"]["unknown_term_gain"] == "60.00"
        assert whole["not_sold"]["gain"] == "-80.00" and whole["losses"]["lots"] == 1
        assert whole["income"]["interest"] == "6.00" and whole["turning_long"] == 1
        assert whole["currency"] == "USD"
        assert unsold["name"] == "Not sold yet" and unsold["value"] == "-80.00"
        assert (unsold["short_term_gain"], unsold["long_term_gain"]) == ("120.00", "-200.00")
        assert unsold["lots"] == 3 and unsold["left_out"] == {"holdings_without_lots": 1}
        assert losses["value"] == "-200.00" and losses["lots"] == 1
        assert income["name"] == f"Dividends and interest in {y}"
        assert (income["value"], income["dividends"], income["interest"]) == (
            "6.00",
            "0.00",
            "6.00",
        )
        assert soon["lots"] == 1
        (row,) = soon["soonest"]
        assert row["long_from"] == (today() + timedelta(days=30)).isoformat()
        assert row["shares"] == "1" and "gain" not in row

    def test_a_holding_row_is_the_unsold_reads_row(
        self, admin_client: TestClient, session: Session
    ) -> None:
        world = _world(session)
        broker: Account = world["broker"]
        session.commit()
        read = admin_client.get("/investments/tax/unsold", params={"account": str(broker.id)})
        assert read.status_code == 200, read.text
        row = next(h for h in read.json()["holdings"] if h["lot_count"] == 3)
        request = _ask(
            admin_client,
            _tax(account_id=str(broker.id), part="unsold_holding", symbol=row["symbol"].lower()),
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == f"{row['symbol']} in {broker.path} · 630.00 · Not sold yet"
        (facts,) = _contexts(request["prompt"])
        pairs = {
            "value": "market_value",
            "cost_basis": "lots_cost_basis",
            "lots_value": "lots_value",
            "short_term_gain": "short_term_gain",
            "long_term_gain": "long_term_gain",
            "shares": "quantity",
        }
        for fact, field in pairs.items():
            assert D(facts[fact]) == D(row[field]), fact
        assert facts["lots"] == row["lot_count"] == 3
        assert "not_in_lot" not in facts and "over_count" not in facts
        # Entered in Purser: a sale draws by the account's method (decision 370).
        assert facts["lot_method"] == "fifo"

    def test_a_feed_holding_row_says_the_brokers_closed_lots_decide(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account, symbol, _position = _feed_setup(session)
        session.commit()
        (facts,) = _contexts(
            _ask(
                admin_client,
                _tax(account_id=str(account.id), part="unsold_holding", symbol=symbol),
            )["prompt"]
        )
        assert facts["lot_method"] == "the broker's closed lots decide"

    def test_a_holding_row_is_one_accounts(
        self, admin_client: TestClient, session: Session
    ) -> None:
        world = _world(session)
        broker: Account = world["broker"]
        session.commit()
        no_account = _ask(admin_client, _tax(part="unsold_holding", symbol="QX"), status=422)
        assert "name its account" in no_account["detail"]
        grouped = _ask(
            admin_client,
            _tax(account_id=str(broker.id), group="brokerage", part="unsold_holding", symbol="Q"),
            status=422,
        )
        assert "name its account" in grouped["detail"]
        missing = _ask(
            admin_client,
            _tax(account_id=str(broker.id), part="unsold_holding", symbol="QNOTHELD"),
            status=422,
        )
        assert "QNOTHELD is not held" in missing["detail"]
        stray = _ask(admin_client, _tax(account_id=str(broker.id), symbol="QX"), status=422)
        assert "symbol belongs to part unsold_holding" in stray["detail"]

    def test_the_tables_totals(self, admin_client: TestClient, session: Session) -> None:
        world = _world(session)
        broker: Account = world["broker"]
        session.commit()
        y = _year()
        scope = {"account_id": str(broker.id), "year": y}
        request = _ask(
            admin_client,
            _tax(**scope, part="sold_table"),
            _tax(**scope, part="unsold_table", view="losses"),
            _tax(**scope, part="unsold_table"),
        )
        sold, losses, holdings = _contexts(request["prompt"])
        assert sold["totals"] == {
            "unknown": {
                "rows": 1,
                "shares": "4",
                "proceeds": "100.00",
                "cost_basis": "40.00",
                "gain": "60.00",
            }
        }
        assert sold["sales"] == 1 and sold["rows"] == 1
        assert losses["shown"] == "Losses only" and losses["rows"] == 1
        assert losses["long_term_gain"] == "-200.00" and losses["cost_basis"] == "500.00"
        assert holdings["shown"] == "By holding" and holdings["rows"] == 2
        labels = [a["label"] for a in request["anchors"]]
        assert labels[1] == f"Not sold yet · Losses only · {broker.path}"
        stray = _ask(admin_client, _tax(**scope, part="sold", view="lot"), status=422)
        assert "view belongs to part unsold_table" in stray["detail"]

    def test_the_scope_and_year_are_checked(
        self, admin_client: TestClient, session: Session
    ) -> None:
        broker = _manual(session)
        session.commit()
        future = _ask(
            admin_client, _tax(account_id=str(broker.id), year=today().year + 1), status=422
        )
        assert "calendar year" in future["detail"]
        both = _ask(admin_client, _tax(account_id=str(broker.id), group="brokerage"), status=422)
        assert both["detail"].startswith("Anchor 1 (tax_summary)")
        # No taxable account covered: no currency to name.
        ira = _manual(session, kind="roth_ira")
        session.commit()
        (none,) = _contexts(_ask(admin_client, _tax(account_id=str(ira.id)))["prompt"])
        assert "currency" not in none and none["sold"]["gain"] == "0.00"

    def test_a_change_names_the_lot_and_account_writes(
        self, admin_client: TestClient, session: Session
    ) -> None:
        broker = _manual(session)
        session.commit()
        prompt = _ask(admin_client, _tax(account_id=str(broker.id)), mode="change")["prompt"]
        assert "(upsert_lots)" in prompt and "(update_account)" in prompt
        assert "reverse_position_event" not in prompt


def _rows(client: TestClient, account: Account, year: int) -> list[dict[str, Any]]:
    read = client.get("/investments/tax/sales", params={"account": str(account.id), "year": year})
    assert read.status_code == 200, read.text
    return read.json()["rows"]


class TestSale:
    def test_an_event_sale_drawing_on_lots(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account = _manual(session)
        symbol, position = _two_lots(session, account)
        a = lots.resolve_lot(session, position, "A")
        b = lots.resolve_lot(session, position, "B")
        y = _year()
        _sell(
            session,
            account,
            symbol,
            date(y, 6, 1),
            "9",
            "30",
            allocation=service.AllocationRequest(lots=((a, D(5)), (b, D(4)))),
        )
        session.commit()
        long = next(r for r in _rows(admin_client, account, y) if r["term"] == "long")
        request = _ask(
            admin_client,
            {"kind": "sale", "disposition_id": long["disposition_id"], "year": y, "label": "x"},
        )
        (anchor,) = request["anchors"]
        assert anchor["label"] == f"5 {symbol} sold {date(y, 6, 1)} · 100.00 · {account.path}"
        (facts,) = _contexts(request["prompt"])
        assert facts["bought"] == date(y - 2, 3, 1).isoformat()
        assert (facts["proceeds"], facts["cost_basis"], facts["gain"]) == (
            "150.00",
            "50.00",
            "100.00",
        )
        assert facts["term"] == "long" and facts["cost_source"] == "lot"
        assert facts["origin"] == "event" and facts["method"] == "specific"
        assert "captured_on" not in facts and "wash_sale_adjustment" not in facts
        assert "Start with: tax_summary, list_lots, realized_gains" in request["prompt"]

    def test_the_brokers_closed_lot(self, admin_client: TestClient, session: Session) -> None:
        account, symbol, _position = _feed_setup(session)
        sold = today() - 12 * DAY
        _send(
            session,
            account,
            symbol,
            as_of=today() - 5 * DAY,
            closed=[
                _closed(
                    today() - 400 * DAY,
                    sold,
                    "30",
                    "450",
                    external_ref="A",
                    wash_sale_adjustment=D("12.5"),
                )
            ],
        )
        session.commit()
        (row,) = _rows(admin_client, account, sold.year)
        (facts,) = _contexts(
            _ask(admin_client, {"kind": "sale", "disposition_id": row["disposition_id"]})["prompt"]
        )
        assert facts["origin"] == "capture"
        assert facts["captured_on"] == (today() - 5 * DAY).isoformat()
        assert facts["wash_sale_adjustment"] == "12.50" and facts["term"] == "long"
        assert facts["cost_source"] == "lot"

    def test_a_sell_with_no_disposition_at_average_cost(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account = _manual(session)
        symbol = _symbol()
        y = _year()
        for on, price in ((date(y - 1, 1, 5), "10"), (date(y - 1, 6, 5), "20")):
            service.record_buy(
                session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=D(10),
                price=D(price),
                trade_date=on,
                token=None,
            )
        sale = _sell(session, account, symbol, date(y, 3, 1), "5", "25")
        session.commit()
        request = _ask(admin_client, {"kind": "sale", "event_id": str(sale.event_id), "year": y})
        (facts,) = _contexts(request["prompt"])
        assert facts["cost_source"] == "average" and facts["cost_basis"] == "75.00"
        assert facts["gain"] == "50.00"
        assert "term" not in facts and "bought" not in facts and "method" not in facts
        assert "account_closed" not in facts
        # A closed account's sale says so, and the change template says why.
        account.closed_at = now()
        session.commit()
        closed = _ask(admin_client, {"kind": "sale", "event_id": str(sale.event_id)}, mode="change")
        (facts,) = _contexts(closed["prompt"])
        assert facts["account_closed"] is True
        assert "A closed account's sales cannot be changed" in closed["prompt"]
        account.closed_at = None
        session.commit()
        # A reversed sale is no sale any more.
        service.reverse_event(session, event_id=sale.event_id, token=None)
        session.commit()
        gone = _ask(admin_client, {"kind": "sale", "event_id": str(sale.event_id)}, status=422)
        assert "not a sale" in gone["detail"]

    def test_one_id_exactly(self, admin_client: TestClient) -> None:
        neither = admin_client.post(
            QUEUE,
            json={"mode": "question", "text": "Why?", "anchors": [{"kind": "sale", "year": 2025}]},
        )
        assert neither.status_code == 422

    def test_a_change_reverses_every_lot_row_and_never_corrects_a_basis(
        self, admin_client: TestClient, session: Session
    ) -> None:
        account = _manual(session)
        symbol, _position = _two_lots(session, account)
        y = _year()
        sale = _sell(session, account, symbol, date(y, 6, 1), "3", "30")
        session.commit()
        (row,) = _rows(admin_client, account, y)
        assert row["event_id"] == str(sale.event_id)
        prompt = _ask(
            admin_client, {"kind": "sale", "disposition_id": row["disposition_id"]}, mode="change"
        )["prompt"]
        assert "(reverse_position_event)" in prompt and "(void_closed_lot)" in prompt
        assert "every lot row" in prompt
        assert "correct_lot_basis" not in prompt


class TestWithholding:
    def test_a_sale_and_a_holding_row_withhold_their_amounts_and_tiles_stay(
        self, admin_client: TestClient, session: Session
    ) -> None:
        world = _world(session)
        broker: Account = world["broker"]
        session.commit()
        y = _year()
        (sale,) = _rows(admin_client, broker, y)
        symbol = next(
            h["symbol"]
            for h in admin_client.get(
                "/investments/tax/unsold", params={"account": str(broker.id)}
            ).json()["holdings"]
            if h["lot_count"] == 3
        )
        request = _ask(
            admin_client,
            {"kind": "sale", "event_id": sale["event_id"]},
            _tax(account_id=str(broker.id), part="unsold_holding", symbol=symbol),
            _tax(account_id=str(broker.id), part="unsold"),
        )
        reader, _ = token(admin_client, "read")
        claimed = admin_client.post(
            f"{QUEUE}/{request['id']}/claim?withhold=amount", headers=reader
        )
        assert claimed.status_code == 200, claimed.text
        body = claimed.json()
        sold, holding, tile = _contexts(body["prompt"])
        for hidden in ("proceeds", "cost_basis", "gain"):
            assert hidden not in sold
        assert sold["shares"] == "4"
        for hidden in ("value", "cost_basis", "lots_value", "short_term_gain", "long_term_gain"):
            assert hidden not in holding
        assert holding["lots"] == 3
        # A tile is an aggregate, as on the tax reads.
        assert tile["value"] == "-80.00" and tile["short_term_gain"] == "120.00"
        assert body["anchors"][1]["label"] == f"{symbol} in {broker.path} · Not sold yet"


def test_starting_questions() -> None:
    questions = prompts.starting_questions()
    assert questions["tax_summary"].question[0] == "What should I do before year end?"
    assert questions["tax_summary"].change == ["Bring my lots up to date from the broker."]
    assert questions["sale"].change == ["Reverse this sale."]
    assert "Does this match my 1099-B?" in questions["sale"].question
    for key in ("tax_summary.losses", "tax_summary.unsold_holding", "sale.no_lot"):
        assert questions[key].question
    assert kinds.KINDS["sale"].changes == (
        "reverse_position_event",
        "record_sale",
        "void_closed_lot",
        "upsert_lots",
    )


def test_uncategorized_rows_are_named_as_tax_summary_names_them() -> None:
    from purser.investments.series import Income

    facts = kinds._tax_income(Income(D(40), D(6), 2), "USD")
    assert facts == {
        "value": "46.00",
        "dividends": "40.00",
        "interest": "6.00",
        "uncategorized_rows": 2,
    }
