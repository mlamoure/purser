"""A split schedule leaves the difference uncategorized until someone says
where it goes (#1838, decision 492; amends 189, 308).

The synthetic paycheck of ``test_schedule_lines``: 2500.00 into checking,
written as gross pay 4000.00, taxes -900.00 and 600.00 to savings. Money is
Decimal everywhere (guardrail 1).
"""

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import today
from tests.test_hand_entry_settlement import CHECKING, SAVINGS
from tests.test_schedule_lines import (
    BONUS,
    LINES,
    PAY,
    SALARY,
    TAXES,
    UNCATEGORIZED,
    _feed,
    _head,
    _lines_of,
    _match,
    _seed_pay,
    _split_cards,
    _zero_sum,
)

UNCATEGORIZED_INCOME = "income.uncategorized"
AS_WRITTEN = [
    (SALARY, Decimal("4000.00")),
    (TAXES, Decimal("-900.00")),
    (f"[{SAVINGS}]", Decimal("-600.00")),
]


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed_pay(admin_client)


def _schedule(client: TestClient, **fields: Any) -> dict[str, Any]:
    """As a person or an agent sends it, with no word on the difference."""
    resp = client.post(
        "/schedules",
        json={
            "account": CHECKING,
            "category": SALARY,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "payee": "Example Payroll",
            "lines": LINES,
            "autopost_policy": "wait_for_match",
            **fields,
        },
    )
    assert resp.status_code == 201, resp.text
    out: dict[str, Any] = resp.json()
    return out


def _rule(client: TestClient, schedule: dict[str, Any]) -> tuple[str, str | None]:
    detail = client.get(f"/schedules/{schedule['id']}").json()
    return detail["on_difference"], detail["difference_target"]


def _patch(client: TestClient, schedule: dict[str, Any], **fields: Any) -> tuple[str, str | None]:
    resp = client.patch(f"/schedules/{schedule['id']}", json=fields)
    assert resp.status_code == 200, resp.text
    return _rule(client, schedule)


def _occurrence(client: TestClient, schedule: dict[str, Any]) -> str:
    instances = client.get(f"/schedules/{schedule['id']}").json()["instances"]
    (found,) = [i for i in instances if i["date"] == today().isoformat()]
    return str(found["transaction_id"])


class TestTheDefault:
    def test_a_new_split_schedule_with_no_choice(self, seeded: None, client: TestClient) -> None:
        assert _rule(client, _schedule(client)) == ("uncategorized", None)

    def test_a_schedule_given_its_first_lines(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(client, lines=None, amount=PAY)
        assert _rule(client, schedule) == ("line", None)
        assert _patch(client, schedule, lines=LINES) == ("uncategorized", None)

    def test_a_marked_line_or_a_named_target_is_a_choice(
        self, seeded: None, client: TestClient
    ) -> None:
        marked = [{**LINES[0], "takes_difference": True}, *LINES[1:]]
        assert _rule(client, _schedule(client, lines=marked)) == ("line", None)
        assert _rule(client, _schedule(client, difference_target=TAXES)) == ("line", TAXES)
        later = _schedule(client)
        assert _patch(client, later, lines=marked) == ("line", None)
        named = _schedule(client)
        assert _patch(client, named, difference_target=TAXES) == ("line", TAXES)

    @pytest.mark.parametrize(
        "sent",
        [
            {"on_difference": "line"},
            {"on_difference": "ask"},
            {"on_difference": "category", "difference_target": BONUS},
        ],
    )
    def test_a_rule_that_was_sent_is_kept(
        self, seeded: None, client: TestClient, sent: dict[str, str]
    ) -> None:
        kept = (sent["on_difference"], sent.get("difference_target"))
        schedule = _schedule(client, **sent)
        assert _rule(client, schedule) == kept
        # New lines on a schedule that has some change no rule.
        assert _patch(client, schedule, lines=[*LINES, *LINES[:1]]) == kept

    @pytest.mark.parametrize(
        "had",
        [
            {},
            {"on_difference": "ask"},
            {"on_difference": "category", "difference_target": BONUS},
            {"on_difference": "line", "difference_target": TAXES},
        ],
    )
    def test_cleared_lines_take_their_rule_with_them(
        self, seeded: None, client: TestClient, had: dict[str, str]
    ) -> None:
        schedule = _schedule(client, amount=PAY, **had)
        # The form sends the rule it shows beside the empty lines.
        assert _patch(client, schedule, **had, lines=[]) == ("line", None)
        assert _patch(client, schedule, lines=LINES) == ("uncategorized", None)

    def test_a_loan_payment_after_cleared_lines(self, seeded: None, client: TestClient) -> None:
        loan = client.post(
            "/accounts", json={"name": "Car Loan", "type": "loan", "path": "liabilities.car"}
        )
        assert loan.status_code == 201, loan.text
        schedule = _schedule(client, amount=PAY)
        _patch(client, schedule, lines=[])
        payment = [
            {"category": "[liabilities.car]", "amount": "-400.00"},
            {"category": TAXES, "amount": "-100.00"},
        ]
        assert _patch(client, schedule, lines=payment, amount="-500.00") == ("line", None)

    def test_first_lines_decide_over_a_rule_left_without_lines(
        self, seeded: None, client: TestClient
    ) -> None:
        """A schedule whose lines were cleared before clearing reset the rule."""
        schedule = _schedule(client, lines=None, amount=PAY)
        assert _patch(client, schedule, on_difference="ask") == ("ask", None)
        assert _patch(client, schedule, lines=LINES) == ("uncategorized", None)

    def test_uncategorized_takes_no_target(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(client)
        resp = client.patch(
            f"/schedules/{schedule['id']}",
            json={"on_difference": "uncategorized", "difference_target": TAXES},
        )
        assert resp.status_code == 422 and "takes no target" in resp.text

    def test_no_lines_no_rule_change(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(client, lines=None, amount=PAY)
        assert _patch(client, schedule, payee="Example Employer") == ("line", None)


class TestTheMatch:
    @pytest.mark.parametrize(
        ("amount", "difference", "path"),
        [
            ("2493.60", "-6.40", UNCATEGORIZED_INCOME),
            ("2880.00", "380.00", UNCATEGORIZED_INCOME),
        ],
    )
    @pytest.mark.parametrize("entered", [False, True])
    def test_one_added_line_and_the_row_asks(
        self,
        seeded: None,
        client: TestClient,
        amount: str,
        difference: str,
        path: str,
        entered: bool,
    ) -> None:
        schedule = _schedule(client)
        occurrence = _occurrence(client, schedule)
        if entered:
            assert client.post(f"/expected/{occurrence}/enter").is_success
        bank = _feed(amount)
        match = _match(client, occurrence, bank)
        assert _lines_of(client, bank) == [*AS_WRITTEN, (path, Decimal(difference))]
        assert client.get(f"/transactions/{_head(bank)}").json()["needs_review"] is True
        assert _split_cards(client) == []
        _zero_sum()
        assert client.post(f"/matching/{match}/unmatch").is_success
        assert _lines_of(client, bank) == []

    def test_the_exact_amount_adds_no_line(self, seeded: None, client: TestClient) -> None:
        bank = _feed(PAY)
        _match(client, _occurrence(client, _schedule(client)), bank)
        assert _lines_of(client, bank) == AS_WRITTEN
        assert client.get(f"/transactions/{_head(bank)}").json()["needs_review"] is False

    def test_the_preview_says_the_same(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(client, match_days=3)
        occurrence = _occurrence(client, schedule)
        bank = _feed("2493.60", payee="Example Payroll")
        resp = client.post("/matching/match", json={"expected_id": occurrence, "posted_id": bank})
        assert resp.status_code == 200, resp.text
        back = client.post(f"/matching/{resp.json()['id']}/review")
        assert back.status_code == 200, back.text
        (card,) = client.get("/matching/proposed").json()
        assert [line["target"] for line in card["recorded_lines"]][-1] == UNCATEGORIZED_INCOME
        added = card["recorded_lines"][-1]
        assert Decimal(added["difference"]) == Decimal("-6.40")
        assert added["scheduled_amount"] is None and card["asks_first"] is False

    def test_an_estimate_entered_on_its_day(self, seeded: None, client: TestClient) -> None:
        """The estimate differs from the lines: one line at entry too."""
        schedule = _schedule(client, amount_type="estimated", estimate_basis="last", amount="2600")
        occurrence = _occurrence(client, schedule)
        assert client.post(f"/expected/{occurrence}/enter").is_success
        assert _lines_of(client, occurrence) == [
            *AS_WRITTEN,
            (UNCATEGORIZED_INCOME, Decimal("100.00")),
        ]
        _zero_sum()

    def test_account_lines_alone(self, seeded: None, client: TestClient) -> None:
        """No category line to add it to: no question, one added line."""
        resp = client.post(
            "/accounts", json={"name": "Reserve", "type": "savings", "path": "assets.reserve"}
        )
        assert resp.status_code == 201, resp.text
        lines = [
            {"category": f"[{SAVINGS}]", "amount": "-60.00"},
            {"category": "[assets.reserve]", "amount": "-40.00"},
        ]
        schedule = _schedule(client, lines=lines, category=TAXES)
        bank = _feed("-103.00")
        _match(client, _occurrence(client, schedule), bank)
        assert _lines_of(client, bank)[-1] == (UNCATEGORIZED, Decimal("-3.00"))
        assert _split_cards(client) == []


class TestAtEntry:
    def test_a_line_whose_account_closed(self, seeded: None, client: TestClient) -> None:
        """The amount of a line left out at entry joins the difference: one
        uncategorized line, never two."""
        schedule = _schedule(client, amount_type="estimated", estimate_basis="last", amount="2600")
        occurrence = _occurrence(client, schedule)
        accounts = {a["path"]: a["id"] for a in client.get("/accounts").json()}
        assert client.post(f"/accounts/{accounts[SAVINGS]}/close", json={}).is_success
        assert client.post(f"/expected/{occurrence}/enter").is_success
        assert _lines_of(client, occurrence) == [
            (SALARY, Decimal("4000.00")),
            (TAXES, Decimal("-900.00")),
            (UNCATEGORIZED_INCOME, Decimal("-500.00")),
        ]
