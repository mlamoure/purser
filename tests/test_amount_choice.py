# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A schedule's amount as two choices, Amount and Estimate from (#1900)."""

import itertools
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import amount_choice as choices
from purser import schedule_amounts, schedule_form
from purser.amount_choice import Choice, Kind, Request, Settings
from purser.ledger import LedgerError
from purser.models import Account, Schedule
from tests.test_schedule_figures import (  # noqa: F401 (fixture re-export)
    CLOSE_DAY,
    TODAY,
    Setting,
    World,
    post,
    world,
)

D = Decimal
KINDS: tuple[Kind, ...] = ("bill", "transfer", "loan_payment", "card_payment")
RULE = "FREQ=MONTHLY;BYMONTHDAY=28"
START = "2025-01-28"


def offered() -> Iterator[tuple[Kind, Request]]:
    for kind in KINDS:
        for amount_from in choices.offered_amounts(kind):
            for estimate in choices.offered_estimates(kind, amount_from) or (None,):
                amount = D(-40) if amount_from == "fixed" or estimate == "typed" else None
                for count in (1, 3, 6, 12, 24) if estimate == "average" else (None,):
                    yield kind, Request(amount_from, estimate, count, amount, True)
        if kind == "card_payment":
            yield kind, Request("minimum_due", amount=D(40), amount_set=True)


class TestTranslation:
    def test_every_choice_offered_reads_back_as_chosen(self) -> None:
        for kind, request in offered():
            settings = choices.edited(None, request, kind=kind)
            assert choices.shown(settings, kind) == Choice(
                request.amount_from or "", request.estimate_from, request.estimate_count
            )
            # Saving it again as it shows leaves it alone.
            assert choices.edited(settings, request, kind=kind) == settings

    def test_only_an_account_that_can_owe_has_its_balance_paid(self) -> None:
        kinds = {
            account: choices.kind_of(Account(type=account))
            for account in ("credit_card", "loan", "checking", "savings", "brokerage", "property")
        }
        assert {
            account
            for account, kind in kinds.items()
            if "current_balance" in choices.offered_amounts(kind)
        } == {"credit_card", "loan"}
        with pytest.raises(LedgerError, match="must be one of fixed, estimate here"):
            choices.edited(None, Request("current_balance"), kind=kinds["savings"])

    def test_a_card_payment_is_money_out_whichever_sign_is_typed(self) -> None:
        for size in (D(40), D(-40)):
            saved = choices.edited(
                None, Request("fixed", amount=size, amount_set=True), kind="card_payment"
            )
            assert saved.amount == D(-40)

    def test_leaving_another_choice_does_not_make_its_amount_the_minimum(self) -> None:
        fixed = Settings("fixed", D(-250))
        saved = choices.edited(fixed, Request("minimum_due", "average"), kind="card_payment")
        assert saved.amount is None

    @pytest.mark.parametrize(
        ("kind", "request_", "says"),
        [
            ("bill", Request("statement_balance"), "fixed, estimate"),
            ("card_payment", Request("estimate"), "statement_balance, current_balance"),
            ("bill", Request("estimate", "none"), "last, average, last_year, typed"),
            ("card_payment", Request("minimum_due", "typed"), "last, average, last_year"),
            ("bill", Request("fixed", "last", None, D(-1), True), "does not apply to fixed"),
            ("bill", Request("fixed"), "needs an amount"),
            ("bill", Request("estimate", "typed"), "needs an amount"),
            ("bill", Request("estimate", "last", 3), "goes with estimate_from=average"),
            ("bill", Request("estimate", "average", 25), "1 to 24"),
            ("card_payment", Request("current_balance", "balance"), "typed, none"),
        ],
    )
    def test_a_choice_not_offered_names_those_that_are(
        self, kind: Kind, request_: Request, says: str
    ) -> None:
        with pytest.raises(LedgerError, match=says):
            choices.edited(None, request_, kind=kind)

    def test_a_card_paid_from_its_own_past_payments_lists_that_until_it_is_changed(self) -> None:
        past = Settings("estimated", None, "rolling_avg_3")
        current = choices.shown(past, "card_payment")
        assert current == Choice("estimate", "average", 3)
        assert choices.offered_amounts("card_payment", current)[-1] == "estimate"
        assert "estimate" not in choices.offered_amounts("card_payment")
        kept = choices.edited(past, Request(estimate_from="last"), kind="card_payment")
        assert choices.shown(kept, "card_payment") == Choice("estimate", "last")
        changed = choices.edited(past, Request("current_balance"), kind="card_payment")
        assert "estimate" not in choices.offered_amounts(
            "card_payment", choices.shown(changed, "card_payment")
        )

    @pytest.mark.parametrize("close_day", [None, 5])
    def test_a_request_that_names_only_the_later_estimate_gets_it(
        self, close_day: int | None
    ) -> None:
        asked = Settings(
            "estimated",
            None,
            "rolling_avg_3",
            None,
            "statement_balance",
            "same_cycle_last_year",
        )
        saved = choices.from_old_names(asked, "card_payment", close_day, only_later=True)
        assert choices.shown(saved, "card_payment") == Choice("statement_balance", "last_year")


def saved(
    world: World,
    to: str,
    request: Request,
    *,
    close_day: int | None = CLOSE_DAY,
    payments: int = 0,
    empty_card: bool = False,
) -> Schedule:
    """A schedule in the test's world with ``request`` as its amount."""
    if request.amount is not None:
        request = replace(request, amount=request.amount.quantize(D("0.0001")))
    schedule = world.schedule(
        Setting(
            to,
            "fixed",
            None,
            "-1.00",
            close_day=close_day,
            payments=payments,
            empty_card=empty_card,
        )
    )
    kind: Kind = "card_payment" if to == "card" else "bill"
    choices.edited(None, request, kind=kind).put(schedule)
    world.session.flush()
    return schedule


def next_three(world: World, schedule: Schedule) -> list[str]:
    return [
        f"{'≈' if p.estimated else '='} {p.amount} {p.source}"
        for p in schedule_amounts.next_payments(world.session, schedule, 3)
    ]


OPEN = "≈ -376.2220 50.00 charged so far, plus 12.55 a day until Apr 5"
CLOSED = "= -351.0000 Statement closed Mar 5"


class TestSizing:
    def test_any_count_of_payments(self, world: World) -> None:
        schedule = saved(world, "bill", Request("estimate", "average", 4), payments=5)
        # 101 to 105, newest first.
        assert next_three(world, schedule) == ["≈ -102.5000 Average of the last 4 payments"] * 3

    def test_a_typed_estimate_ignores_the_history(self, world: World) -> None:
        schedule = saved(
            world, "bill", Request("estimate", "typed", None, D(-80), True), payments=5
        )
        assert next_three(world, schedule) == ["≈ -80.0000 An amount you typed"] * 3
        assert schedule.amount_type == "estimated"

    def test_same_time_last_year_takes_each_payments_own(self, world: World) -> None:
        schedule = saved(world, "bill", Request("estimate", "last_year"), payments=11)
        # Paid on the 27th of each of the last eleven months: April 2025 is
        # the earliest, so March has nothing a year back.
        assert next_three(world, schedule) == [
            "≈ -102.0000 Average of the last 3 payments",
            "≈ -111.0000 The payment of Apr 27, 2025",
            "≈ -110.0000 The payment of May 27, 2025",
        ]

    def test_same_time_last_year_without_history(self, world: World) -> None:
        schedule = saved(world, "bill", Request("estimate", "last_year", None, D(-90), True))
        assert (
            next_three(world, schedule) == ["≈ -90.0000 Amount until there are past payments"] * 3
        )

    def test_the_last_statement(self, world: World) -> None:
        schedule = saved(world, "card", Request("statement_balance", "last"))
        assert next_three(world, schedule) == [
            CLOSED,
            OPEN,
            "≈ -351.0000 The last statement, closed Mar 5",
        ]

    def test_an_empty_minimum_due(self, world: World) -> None:
        schedule = saved(world, "card", Request("minimum_due", "average"))
        assert next_three(world, schedule) == ["≈ -40.0000 40.00 minimum"] * 3

    def test_what_a_minimum_leaves_unpaid_stays_on_the_card(self, world: World) -> None:
        spend = [(world.card, D(-6000)), (world.spending, D(6000))]
        post(world.session, date(2026, 3, 4), spend, "posted")
        schedule = saved(world, "card", Request("minimum_due", "last"))
        assert next_three(world, schedule) == [
            "≈ -63.5100 1% of a statement of 6,351.00",
            # 6,351.00 less the 63.51, plus the 50.00 charged since and the usual
            # daily spending until it closes.
            "≈ -75.2559 1% of a statement of 7,525.59",
            "≈ -63.5100 1% of a statement of 6,351.00",
        ]

    def test_a_small_statement_is_due_in_full(self, world: World) -> None:
        for on, amount in ((date(2026, 3, 1), D(-25)),):
            legs = [(world.unused, amount), (world.spending, -amount)]
            post(world.session, on, legs, "posted")
        schedule = saved(world, "card", Request("minimum_due", "last"), empty_card=True)
        assert next_three(world, schedule)[0] == "≈ -25.0000 The whole statement, under 40.00"

    def test_a_typed_minimum_never_pays_more_than_is_owed(self, world: World) -> None:
        schedule = saved(world, "card", Request("minimum_due", amount=D(400), amount_set=True))
        assert next_three(world, schedule)[0] == CLOSED

    @pytest.mark.parametrize("amount_from", ["statement_balance", "minimum_due"])
    def test_without_a_closing_day_past_payments_say(self, world: World, amount_from: str) -> None:
        request = Request(amount_from, "average", 4)
        schedule = saved(world, "card", request, close_day=None, payments=5)
        assert next_three(world, schedule) == ["≈ -102.5000 Average of the last 4 payments"] * 3

    def test_current_balance_without_a_closing_day(self, world: World) -> None:
        request = Request("current_balance", "average", 4)
        schedule = saved(world, "card", request, close_day=None, payments=5)
        assert next_three(world, schedule) == [
            "≈ -401.0000 401.00 owed today",
            *["≈ -102.5000 Average of the last 4 payments"] * 2,
        ]

    def test_no_estimate_plans_only_what_the_card_says(self, world: World) -> None:
        schedule = saved(world, "card", Request("statement_balance", "none"))
        assert next_three(world, schedule) == [
            CLOSED,
            "≈ -50.0000 50.00 charged so far",
            "= None No estimate",
        ]


class TestApi:
    @pytest.fixture
    def client(self, world: World, admin_client: TestClient) -> TestClient:
        world.session.commit()
        return admin_client

    def _create(self, client: TestClient, status: int = 201, **body: object) -> dict[str, Any]:
        resp = client.post(
            "/schedules",
            json={
                "account": "assets.checking",
                "payee": "Example Utility",
                "rrule": RULE,
                "dtstart": START,
                "autopost_policy": "wait_for_match",
                **body,
            },
        )
        assert resp.status_code == status, resp.text
        return dict(resp.json())

    def _card(self, client: TestClient, status: int = 201, **body: object) -> dict[str, Any]:
        other = {"counterparty_account": "liabilities.card", "payee": None}
        return self._create(client, status, **other, **body)

    def _patch(self, client: TestClient, id_: str, status: int = 200, **body: object) -> Any:
        resp = client.patch(f"/schedules/{id_}", json=body)
        assert resp.status_code == status, resp.text
        return resp.json()

    def _choice(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(
            row[k]
            for k in ("amount_from", "estimate_from", "estimate_count", "statement_close_day")
        )

    def test_the_closing_day_is_saved_on_the_card(self, client: TestClient) -> None:
        row = self._card(client, amount_from="statement_balance", statement_close_day=CLOSE_DAY)
        assert self._choice(row) == ("statement_balance", "average", 6, CLOSE_DAY)
        accounts = {a["path"]: a for a in client.get("/accounts").json()}
        assert accounts["liabilities.card"]["statement_close_day"] == CLOSE_DAY
        first, second = client.get(f"/schedules/{row['id']}").json()["instances"][-2:]
        assert (first["amount"], second["amount"]) == ("-351.0000", "-376.2220")
        # Left out keeps it, null clears it.
        assert self._patch(client, row["id"], memo="Card")["statement_close_day"] == CLOSE_DAY
        assert (
            self._patch(client, row["id"], statement_close_day=None)["statement_close_day"] is None
        )

    def test_only_a_card_payment_has_a_closing_day(self, client: TestClient) -> None:
        body = self._create(client, 422, amount="-5.00", statement_close_day=3)
        assert "credit card" in body["detail"]
        for propose in ({"propose": True},):
            body = self._card(
                client, 422, amount_from="statement_balance", statement_close_day=3, **propose
            )
            assert "the card's own setting" in body["detail"]

    def test_old_and_new_names_do_not_mix(self, client: TestClient) -> None:
        body = self._create(client, 422, amount_from="estimate", amount_type="estimated")
        assert "amount_type" in body["detail"] and "amount_from" in body["detail"]

    def test_null_clears_the_amount_only_beside_a_new_name(self, client: TestClient) -> None:
        row = self._card(
            client, amount_from="minimum_due", amount="35.00", statement_close_day=CLOSE_DAY
        )
        assert row["amount"] == "-35.0000" and row["estimate_from"] is None
        assert self._patch(client, row["id"], amount=None)["amount"] == "-35.0000"
        emptied = self._patch(client, row["id"], amount_from="minimum_due", amount=None)
        assert emptied["amount"] is None
        assert self._choice(emptied) == ("minimum_due", "average", 6, CLOSE_DAY)

    def test_a_released_app_keeps_a_count_it_does_not_know(self, client: TestClient) -> None:
        row = self._create(
            client, amount_from="estimate", estimate_from="average", estimate_count=5
        )
        assert (row["estimate_basis"], row["estimate_window"]) == ("rolling_avg", 5)
        again = self._patch(
            client,
            row["id"],
            amount_type="estimated",
            estimate_basis="rolling_avg",
            amount=None,
            payment_amount=None,
            later_estimate=None,
            later_window=None,
        )
        assert self._choice(again)[:3] == ("estimate", "average", 5)

    def test_the_match_default_follows_the_choice(self, client: TestClient) -> None:
        row = self._create(client, amount="-20.00")
        assert (row["amount_from"], row["amount_match"]) == ("fixed", "exact")
        row = self._patch(client, row["id"], amount_from="estimate", estimate_from="typed")
        assert (row["amount"], row["amount_match"]) == ("-20.0000", "any")

    def test_a_list_of_schedules_says_the_choices(self, client: TestClient) -> None:
        self._card(client, amount_from="current_balance", statement_close_day=CLOSE_DAY)
        [row] = client.get("/schedules").json()
        assert self._choice(row) == ("current_balance", "average", 6, CLOSE_DAY)

    # --- the form -------------------------------------------------------

    def _form(self, client: TestClient, **params: str) -> dict[str, Any]:
        resp = client.get("/schedules/amount-form", params=params)
        assert resp.status_code == 200, resp.text
        return dict(resp.json())

    def _fields(self, form: dict[str, Any]) -> dict[str, Any]:
        return {
            c["value"]: (c["fields"], {e["value"]: e["fields"] for e in c["estimate_choices"]})
            for c in form["amount_from"]["choices"]
        }

    def test_a_bills_form(self, client: TestClient) -> None:
        form = self._form(client)
        first = ["first_amount"]
        assert self._fields(form) == {
            "fixed": (["amount"], {}),
            "estimate": (
                ["estimate_from"],
                {
                    "last": first,
                    "average": ["estimate_count", *first],
                    "last_year": first,
                    "typed": ["amount"],
                },
            ),
        }
        fixed = form["amount_from"]["choices"][0]
        assert (fixed["amount_sign"], fixed["amount_help"]) == ("signed", "Negative = money out")
        assert (fixed["amount_match"], fixed["amount_required"]) == ("exact", True)
        assert form["statement_close_day"] is None
        assert form["values"]["amount_from"] == "fixed"
        assert fixed["estimate_choices_without_close_day"] is None

    def test_a_card_payments_form(self, client: TestClient) -> None:
        form = self._form(client, counterparty_account="liabilities.card")
        fields = self._fields(form)
        assert list(fields) == ["statement_balance", "current_balance", "minimum_due", "fixed"]
        assert list(fields["current_balance"][1]) == [
            "last",
            "average",
            "last_year",
            "typed",
            "none",
        ]
        assert fields["minimum_due"] == (
            ["statement_close_day", "amount", "estimate_from"],
            {"last": [], "average": ["estimate_count"], "last_year": []},
        )
        assert form["values"] == {
            "amount_from": "statement_balance",
            "estimate_from": "average",
            "estimate_count": 6,
            "amount": None,
            "statement_close_day": None,
        }
        assert {
            c["amount_sign"] for c in form["amount_from"]["choices"] if "amount" in c["fields"]
        } == {"positive"}
        # Without a closing day the estimate reads this schedule's payments; the card's
        # two years of statements count once the day is known.
        average = {
            key: next(e for e in form["amount_from"]["choices"][0][key] if e["value"] == "average")
            for key in ("estimate_choices", "estimate_choices_without_close_day")
        }
        assert [(e["unit"], e["fields"]) for e in average.values()] == [
            ("statements", ["estimate_count"]),
            ("payments", ["estimate_count", "first_amount"]),
        ]
        # The made-up card is paid in full each month, as its statement stood on the 5th.
        day = form["statement_close_day"]
        assert day["suggestion"].startswith(f"Day {day['suggested']}: ")

    def test_a_loans_balance_can_be_paid_and_a_savings_accounts_cannot(
        self, client: TestClient
    ) -> None:
        listed = {}
        for name, account_type in (("loan", "loan"), ("savings", "savings")):
            path = f"{'liabilities' if name == 'loan' else 'assets'}.other_{name}"
            body = {"name": f"Example {name}", "type": account_type, "path": path}
            assert client.post("/accounts", json=body).status_code == 201
            form = self._form(client, counterparty_account=path)
            listed[form["kind"]] = self._fields(form)
        assert {kind: list(fields) for kind, fields in listed.items()} == {
            "loan_payment": ["fixed", "estimate", "current_balance"],
            "transfer": ["fixed", "estimate"],
        }
        assert listed["loan_payment"]["current_balance"] == ([], {})
        body = self._create(
            client, 422, counterparty_account="assets.other_savings", amount_from="current_balance"
        )
        assert "must be one of fixed, estimate here" in str(body)
        # Nor does an older name bring it back: a schedule moved from the loan to
        # the savings account is estimated from its past payments.
        loan = self._create(
            client, counterparty_account="liabilities.other_loan", amount_from="current_balance"
        )
        moved = self._patch(client, loan["id"], counterparty_account="assets.other_savings")
        assert (moved["amount_from"], moved["estimate_from"]) == ("estimate", "average")
        form = self._form(
            client, counterparty_account="assets.other_savings", schedule_id=loan["id"]
        )
        assert form["values"]["amount_from"] == "estimate"
        # While the form is open on the loan, the savings account starts afresh.
        self._patch(
            client,
            loan["id"],
            counterparty_account="liabilities.other_loan",
            amount_from="current_balance",
        )
        form = self._form(
            client, counterparty_account="assets.other_savings", schedule_id=loan["id"]
        )
        assert form["values"]["amount_from"] == "fixed"

    def test_a_card_paid_from_its_past_payments_keeps_estimate_in_its_list(
        self, client: TestClient
    ) -> None:
        older = {"amount_type": "estimated", "estimate_basis": "rolling_avg_3"}
        row = self._create(client, counterparty_account="liabilities.card", **older)
        form = self._form(client, counterparty_account="liabilities.card", schedule_id=row["id"])
        assert form["values"]["amount_from"] == "estimate"
        assert list(self._fields(form))[-1] == "estimate"
        self._patch(client, row["id"], amount_from="statement_balance")
        form = self._form(client, counterparty_account="liabilities.card", schedule_id=row["id"])
        assert "estimate" not in self._fields(form)

    def test_the_form_of_a_saved_minimum_reads_as_typed(self, client: TestClient) -> None:
        row = self._card(
            client, amount_from="minimum_due", amount="35.00", statement_close_day=CLOSE_DAY
        )
        form = self._form(client, counterparty_account="liabilities.card", schedule_id=row["id"])
        assert form["values"]["amount"] == "35.0000"
        assert form["statement_close_day"]["suggestion"] is None
        # There are statements to estimate from, so no first amount is asked.
        assert not any(
            "first_amount" in fields
            for _, estimates in self._fields(form).values()
            for fields in estimates.values()
        )

    # --- the next payments -----------------------------------------------

    def _next(self, client: TestClient, status: int = 200, **body: object) -> Any:
        resp = client.post(
            "/schedules/next-payments",
            json={"account": "assets.checking", "rrule": RULE, "dtstart": START, **body},
        )
        assert resp.status_code == status, resp.text
        return resp.json()["payments"] if status == 200 else resp.json()

    def test_the_form_previews_before_it_is_saved(self, client: TestClient) -> None:
        card = {"counterparty_account": "liabilities.card", "amount_from": "statement_balance"}
        rows = self._next(client, **card, statement_close_day=CLOSE_DAY)
        assert rows == [
            {
                "date": "2026-03-28",
                "amount": "-351.0000",
                "amount_estimated": False,
                "amount_source": "Statement closed Mar 5",
            },
            {
                "date": "2026-04-28",
                "amount": "-376.2220",
                "amount_estimated": True,
                "amount_source": "50.00 charged so far, plus 12.55 a day until Apr 5",
            },
            {
                "date": "2026-05-28",
                "amount": "-378.5000",
                "amount_estimated": True,
                "amount_source": "Average of the last 6 statements",
            },
        ]
        # Nothing was stored: the card still has no closing day.
        assert [r["amount_source"] for r in self._next(client, **card)] == [
            "No past payments to estimate from"
        ] * 3
        assert client.get("/schedules").json() == []

    def test_an_amount_still_to_be_typed_shows_nothing(self, client: TestClient) -> None:
        assert self._next(client) == []
        assert self._next(client, amount_from="estimate", estimate_from="typed") == []
        assert "needs" not in str(self._next(client, amount_from="estimate", amount="-9.00"))

    def test_an_edit_previews_what_saving_gives(self, client: TestClient) -> None:
        row = self._card(client, amount_from="current_balance", statement_close_day=CLOSE_DAY)
        body = {"amount_from": "statement_balance", "estimate_from": "last"}
        shown = self._next(
            client, schedule_id=row["id"], counterparty_account="liabilities.card", **body
        )
        self._patch(client, row["id"], **body)
        after = client.get(f"/schedules/{row['id']}").json()["instances"]
        assert [(p["date"], p["amount"]) for p in shown][:2] == [
            (i["date"], i["amount"]) for i in after
        ][:2]

    def test_amounts_can_be_withheld(self, client: TestClient) -> None:
        resp = client.post(
            "/schedules/next-payments?withhold=amount",
            json={
                "account": "assets.checking",
                "rrule": RULE,
                "dtstart": START,
                "counterparty_account": "liabilities.card",
                "amount_from": "statement_balance",
                "statement_close_day": CLOSE_DAY,
            },
        )
        assert resp.status_code == 200, resp.text
        for figure in ("351", "376", "50.00", "12.55"):
            assert figure not in resp.text
        row = self._card(client, amount_from="fixed", amount="351.00")
        form = self._form(client, schedule_id=row["id"], withhold="amount")
        assert "351" not in str(form)

    def test_match_preview_takes_the_choices(self, client: TestClient) -> None:
        resp = client.post(
            "/schedules/match-preview",
            json={
                "account": "assets.checking",
                "rrule": RULE,
                "dtstart": START,
                "counterparty_account": "liabilities.card",
                "amount_from": "statement_balance",
                "statement_close_day": CLOSE_DAY,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["expected_amount"], body["expected_basis"]) == (
            "-351.0000",
            "statement_close",
        )
        assert body["amount_low"] is None  # any amount

    # --- proposals ------------------------------------------------------

    def test_a_proposed_card_payment_keeps_its_choices(self, client: TestClient) -> None:
        ref = self._card(client, amount_from="current_balance", estimate_from="last", propose=True)
        [card] = client.get("/suggestions").json()
        assert (card["draft"]["amount_from"], card["draft"]["estimate_from"]) == (
            "current_balance",
            "last",
        )
        resp = client.post(
            f"/suggestions/{ref['suggestion_id']}/decide", json={"decision": "accept"}
        )
        assert resp.status_code == 200, resp.text
        [row] = client.get("/schedules").json()
        assert self._choice(row) == ("current_balance", "last", None, None)

    def test_an_older_app_can_still_edit_a_draft(self, client: TestClient) -> None:
        ref = self._create(
            client, amount_from="estimate", estimate_from="typed", amount="-9.00", propose=True
        )
        resp = client.post(
            f"/suggestions/{ref['suggestion_id']}/decide",
            json={
                "decision": "edit_then_accept",
                "edits": {"amount_type": "fixed", "estimate_basis": None, "amount": "-10.00"},
            },
        )
        assert resp.status_code == 200, resp.text
        [row] = client.get("/schedules").json()
        assert (row["amount_from"], row["amount"]) == ("fixed", "-10.0000")

    def test_a_change_card_shows_the_choices(self, client: TestClient) -> None:
        row = self._create(client, amount="-20.00")
        self._patch(
            client,
            row["id"],
            propose=True,
            amount_from="estimate",
            estimate_from="average",
            estimate_count=5,
        )
        [card] = client.get("/suggestions").json()
        keys = ("amount_from", "estimate_from", "estimate_count")
        assert [card["draft"]["current"][k] for k in keys] == ["fixed", None, None]
        assert [card["draft"]["proposed"][k] for k in keys] == ["estimate", "average", 5]
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        [row] = client.get("/schedules").json()
        assert self._choice(row)[:3] == ("estimate", "average", 5)


def test_the_form_lists_no_two_choices_alike(world: World) -> None:
    for ref in (None, "liabilities.card", "liabilities.loan"):
        form = schedule_form.amount_form(world.session, counterparty_ref=ref, schedule_id=None)
        for choice in form["amount_from"]["choices"]:
            labels = [e["label"] for e in choice["estimate_choices"]]
            assert len(labels) == len(set(labels))
        labels = [c["label"] for c in form["amount_from"]["choices"]]
        assert all(a != b for a, b in itertools.pairwise(labels))
    assert date(2026, 3, 10) == TODAY
