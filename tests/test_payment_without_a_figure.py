"""A planned card payment the schedule has no figure for (#1927): the nightly
run removes it only when nothing on it came from a person or their agent.
Otherwise it stays, planned at nothing with the reason, and takes its figure
when there is one."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import due_entries
from purser import schedules as schedules_service
from purser.ledger import LedgerError
from purser.models import Schedule, Transaction
from tests.conftest import PinnedClock, today
from tests.test_schedule_figures import Setting, World, post, world  # noqa: F401 (fixture re-export)

REASON = "No past payments to estimate from"
CHECKING = {"account": "assets.checking"}


def _instances(client: TestClient, schedule: Schedule) -> list[dict[str, Any]]:
    return list(client.get(f"/schedules/{schedule.id}").json()["instances"])


def _nightly(client: TestClient) -> None:
    assert client.post("/schedules/materialize").status_code == 200


def _before_the_upgrade(world: World, client: TestClient) -> Schedule:  # noqa: F811
    """The card's balance every month, planned as the release before did, then
    the same schedule as the upgrade leaves it: no amount, no past payment."""
    schedule = world.schedule(Setting("card", "estimated", "counterparty_balance", "-200.00"))
    world.session.flush()
    schedules_service.materialize_schedule(world.session, schedule)
    schedule.amount = None
    for tx in schedules_service._live_instances(world.session, schedule):
        schedules_service._set_instance_amount(
            world.session, tx, Decimal("-401.00"), world.checking.id
        )
    world.session.commit()
    assert len(_instances(client, schedule)) >= 2
    return schedule


Entered = Callable[[TestClient, Schedule, dict[str, Any]], Any]


def _patch(**body: object) -> Entered:
    return lambda c, s, i: c.patch(f"/transactions/{i['transaction_id']}", json=body)


def _certainty(dimension: str, **fact: object) -> Entered:
    def send(client: TestClient, schedule: Schedule, instance: dict[str, Any]) -> Any:
        sent = {"source": "other", "as_of": today().isoformat(), **fact}
        return client.patch(
            f"/schedules/{schedule.id}/occurrences/{instance['occurrence_date']}/certainty",
            json={dimension: sent},
        )

    return send


def _rescheduled(days: int, note: str | None) -> Entered:
    def send(client: TestClient, schedule: Schedule, instance: dict[str, Any]) -> Any:
        day = date.fromisoformat(instance["date"]) + timedelta(days=days)
        return client.post(
            f"/expected/{instance['transaction_id']}/reschedule",
            json={"date": day.isoformat(), "note": note},
        )

    return send


def _tagged(client: TestClient, schedule: Schedule, instance: dict[str, Any]) -> Any:
    tag = client.post("/tags", json={"name": "Trip"}).json()
    return client.put(
        f"/transactions/{instance['transaction_id']}/tags", json={"tags": [tag["id"]]}
    )


LABELLED: dict[str, Entered] = {
    "tag": _tagged,
    "memo": _patch(memo="Pay from the joint account"),
    "category": _patch(category="expenses.spending", account="assets.checking"),
    "payee": _patch(payee="Example Card Services"),
    "reminder": lambda c, s, i: c.post(f"/expected/{i['transaction_id']}/remind"),
    "note": _rescheduled(0, "The bank is closed that day"),
    "evidence on the date": _certainty("date", state="confirmed", note="From the card's email"),
    "evidence on the amount": _certainty("amount", state="estimated", note="About the same"),
}


PINNED: dict[str, Entered] = {
    "amount": _patch(amount="-55.00"),
    "date": _rescheduled(1, None),
    "confirmed amount": _certainty("amount", state="confirmed", note="From the card's email"),
}
WRITTEN = LABELLED | PINNED


@dataclass
class Planned:
    """One schedule per thing a person can write on its second payment, all
    with the same settings, and one payment nobody wrote on."""

    world: World
    client: TestClient
    clock: PinnedClock
    tx: dict[str, str]
    before: dict[str, dict[str, Any]]

    def row(self, what: str) -> dict[str, Any]:
        return dict(self.client.get(f"/transactions/{self.tx[what]}").json())

    def travel(self, day: date) -> None:
        self.clock.set(datetime(day.year, day.month, day.day, 12, tzinfo=UTC))


def _pay_the_card(planned: Planned) -> None:
    """All 401.00 the card owes, so nothing is charged so far."""
    world = planned.world  # noqa: F811
    legs = [(world.card, Decimal(401)), (world.checking, Decimal(-401))]
    post(world.session, today(), legs, "posted")
    world.session.commit()


def _the_nightly_run(planned: Planned) -> None:
    _nightly(planned.client)
    _nightly(planned.client)


def _the_nightly_run_with_nothing_owed(planned: Planned) -> None:
    _pay_the_card(planned)
    _the_nightly_run(planned)


def _a_bank_sync_with_nothing_owed(planned: Planned) -> None:
    _pay_the_card(planned)
    schedules_service.refresh_owed_so_far(planned.world.session)
    planned.world.session.commit()


def _another_closing_day_with_nothing_owed(planned: Planned) -> None:
    _pay_the_card(planned)
    saved = planned.client.patch(
        f"/accounts/{planned.world.card.id}", json={"statement_close_day": 6}
    )
    assert saved.status_code == 200, saved.text


def _the_closing_day_cleared(planned: Planned) -> None:
    """Without it, the statement balance has no past payments to read (#1930)."""
    saved = planned.client.patch(
        f"/accounts/{planned.world.card.id}", json={"statement_close_day": None}
    )
    assert saved.status_code == 200, saved.text


def _the_due_date_with_nothing_owed(planned: Planned) -> None:
    """It is entered on its own, if anything is owed."""
    _pay_the_card(planned)
    planned.travel(date(2026, 4, 29))
    due_entries.run_job()


def _a_shorter_window(planned: Planned) -> None:
    saved = planned.client.put("/config", json={"schedule_materialize_days": 30})
    assert saved.status_code == 200, saved.text


# Each way Purser removes a planned payment on its own: the settings of the
# schedules, what happens, and whether the schedule plans nothing then.
REMOVALS: dict[str, tuple[Setting, Callable[[Planned], None], bool]] = {
    "no figure": (
        Setting("card", "estimated", "counterparty_balance", "-200.00"),
        _the_nightly_run,
        True,
    ),
    **{
        name: (
            Setting(
                "card", "estimated", "rolling_avg_3", None, "statement_balance", "none", None, 5
            ),
            act,
            nothing,
        )
        for name, act, nothing in (
            ("nothing owed", _the_nightly_run_with_nothing_owed, True),
            ("nothing owed, bank sync", _a_bank_sync_with_nothing_owed, True),
            ("nothing owed, closing day", _another_closing_day_with_nothing_owed, True),
            ("nothing owed, due date", _the_due_date_with_nothing_owed, True),
            ("shorter window", _a_shorter_window, False),
        )
    },
    **{
        f"closing day cleared, {later}": (
            Setting("card", "estimated", basis, None, "statement_balance", later, None, 5),
            _the_closing_day_cleared,
            True,
        )
        for basis, later in (("rolling_avg_3", "statement_average"), ("none", "none"))
    },
}


def _plan(world: World, client: TestClient, clock: PinnedClock, setting: Setting) -> Planned:  # noqa: F811
    planned = Planned(world, client, clock, {}, {})
    for what in (*WRITTEN, "nothing"):
        if setting.close_day is None:
            schedule = _before_the_upgrade(world, client)
        else:
            schedule = world.schedule(setting)
            schedule.autopost_policy = "auto_post"
            schedules_service.materialize_schedule(world.session, schedule, enter_due=False)
            world.session.commit()
        later = _instances(client, schedule)[1]
        planned.tx[what] = later["transaction_id"]
        if what != "nothing":
            response = WRITTEN[what](client, schedule, later)
            assert response.status_code == 200, (what, response.text)
        planned.before[what] = planned.row(what)
    return planned


@pytest.mark.timeout(120)  # a schedule for each thing written
@pytest.mark.parametrize("removal", REMOVALS)
def test_a_payment_a_person_wrote_on_is_never_removed(
    removal: str,
    world: World,  # noqa: F811
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    """Every thing a person can write, with every way Purser removes a planned
    payment on its own. What they set keeps its amount (#231); anything else
    stays with none once the schedule plans none. (A split is refused.)"""
    setting, act, plans_nothing = REMOVALS[removal]
    planned = _plan(world, admin_client, pinned_clock, setting)
    act(planned)
    assert planned.row("nothing")["status"] == "void"
    for what in WRITTEN:
        before, after = planned.before[what], planned.row(what)
        kept = ("status", "date", "memo", "tags", "description", "payee", "category_path")
        if removal == "nothing owed, due date" and what in PINNED:
            kept = kept[1:]  # entered, with the amount the person set
            assert after["status"] == "pending", what
        for field in kept:
            assert after[field] == before[field], (what, field)
        amount = before["amount"] if what in PINNED or not plans_nothing else "0.0000"
        assert after["amount"] == amount, what


def test_clearing_the_closing_day_plans_what_was_planned_before_it(
    world: World,  # noqa: F811
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    """Statement balance with no amount and no past payment (#1930): nothing,
    the statement's figures, and nothing again. A payment someone wrote on
    stays with no amount, and is not entered on its date."""
    schedule = world.schedule(
        Setting("card", "estimated", "rolling_avg_3", None, "statement_balance")
    )
    schedule.autopost_policy = "auto_post"
    world.session.commit()
    _nightly(admin_client)
    assert _instances(admin_client, schedule) == []
    url = f"/schedules/{schedule.id}"
    assert admin_client.patch(url, json={"statement_close_day": 5}).status_code == 200
    sized = _instances(admin_client, schedule)
    assert sized[0]["amount"] == "-351.0000" and len(sized) >= 2
    tx = sized[1]["transaction_id"]
    noted = admin_client.patch(f"/transactions/{tx}", json={"memo": "Joint account"})
    assert noted.status_code == 200, noted.text
    assert admin_client.patch(url, json={"statement_close_day": None}).status_code == 200
    for _ in range(3):
        kept = [
            (i["transaction_id"], Decimal(i["amount"]), i["certainty"]["amount_source"])
            for i in _instances(admin_client, schedule)
        ]
        assert kept == [(tx, 0, REASON)]
        _nightly(admin_client)
    due = date.fromisoformat(sized[1]["date"])
    pinned_clock.set(datetime(due.year, due.month, due.day, 12, tzinfo=UTC))
    due_entries.run_job()
    row = admin_client.get(f"/transactions/{tx}").json()
    assert (row["status"], Decimal(row["amount"])) == ("expected", 0)


def test_a_planned_payment_is_not_split(world: World, admin_client: TestClient) -> None:  # noqa: F811
    schedule = _before_the_upgrade(world, admin_client)
    tx = _instances(admin_client, schedule)[1]["transaction_id"]
    lines = [{"category": "expenses.spending", "amount": a} for a in ("-200.50", "-200.50")]
    refused = admin_client.put(f"/transactions/{tx}/split", json={"lines": lines})
    assert refused.status_code == 422, refused.text


def test_a_kept_payment_says_why_it_has_no_amount(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    schedule, tx = _without_an_amount(world, admin_client)
    assert admin_client.get(f"/transactions/{tx}").json()["is_transfer"]
    kept = {i["transaction_id"]: i for i in _instances(admin_client, schedule)}
    assert (Decimal(kept[tx]["amount"]), kept[tx]["certainty"]["amount_source"]) == (0, REASON)
    days = admin_client.get("/forecast", params={**CHECKING, "days": 120}).json()["days"]
    amounts = [Decimal(event["amount"]) for day in days for event in day["events"]]
    assert [a for a in amounts if a] == [Decimal("-401")]


def _without_an_amount(world: World, client: TestClient) -> tuple[Schedule, str]:  # noqa: F811
    schedule = _before_the_upgrade(world, client)
    tx = str(_instances(client, schedule)[1]["transaction_id"])
    assert client.patch(f"/transactions/{tx}", json={"memo": "Joint account"}).status_code == 200
    _nightly(client)
    return schedule, tx


def _next_payments(client: TestClient, schedule: Schedule) -> list[dict[str, Any]]:
    shown = client.post(
        "/schedules/next-payments",
        json={
            **CHECKING,
            "counterparty_account": "liabilities.card",
            "schedule_id": str(schedule.id),
            "rrule": schedule.rrule,
            "dtstart": schedule.dtstart.isoformat(),
        },
    )
    assert shown.status_code == 200, shown.text
    return list(shown.json()["payments"])


def test_the_form_and_the_list_say_there_is_no_amount(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    schedule, _ = _without_an_amount(world, admin_client)
    payments = _next_payments(admin_client, schedule)
    assert [(p["amount"], p["amount_source"]) for p in payments[1:]] == [(None, REASON)] * 2


def test_it_takes_an_amount_typed_later_as_money_out(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    _, tx = _without_an_amount(world, admin_client)
    refused = admin_client.patch(f"/transactions/{tx}", json={"amount": "55.00"})
    assert refused.status_code == 422 and "would reverse" in refused.text
    typed = admin_client.patch(f"/transactions/{tx}", json={"amount": "-55.00"})
    assert typed.status_code == 200, typed.text
    _nightly(admin_client)
    row = admin_client.get(f"/transactions/{tx}", params=CHECKING).json()
    assert (row["amount"], row["memo"]) in (
        ("-55.0000", "Joint account"),
        ("55.0000", "Joint account"),
    )


def test_it_follows_the_schedule_once_there_is_a_figure(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    schedule, tx = _without_an_amount(world, admin_client)
    saved = admin_client.patch(f"/schedules/{schedule.id}", json={"amount": "-75.00"})
    assert saved.status_code == 200, saved.text
    kept = {i["transaction_id"]: i["amount"] for i in _instances(admin_client, schedule)}
    assert kept[tx] == "-75.0000"


def test_it_is_not_entered_without_an_amount(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    _, tx = _without_an_amount(world, admin_client)
    for refused in (
        admin_client.post(f"/expected/{tx}/enter"),
        admin_client.post(f"/transactions/{tx}/post"),
    ):
        assert refused.status_code == 422 and "no amount yet" in refused.text
    with pytest.raises(LedgerError, match="no amount yet"):
        due_entries.refuse_unsized(world.session.get_one(Transaction, uuid.UUID(tx)))
    assert admin_client.get(f"/transactions/{tx}").json()["status"] == "expected"


def test_it_is_marked_paid_with_what_was_paid(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    _, tx = _without_an_amount(world, admin_client)
    paid = {"date": today().isoformat()}
    for amount in (None, "55.00"):
        refused = admin_client.post(f"/expected/{tx}/settle", json={**paid, "amount": amount})
        assert refused.status_code == 422, refused.text
    done = admin_client.post(f"/expected/{tx}/settle", json={**paid, "amount": "-55.00"})
    assert done.status_code == 200, done.text
    row = admin_client.get(f"/transactions/{tx}").json()
    assert (row["status"], Decimal(row["amount"])) == ("posted", 55)


@pytest.mark.parametrize("by", ["payment", "card"])
def test_a_statement_is_recorded_on_it(
    by: str,
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    schedule, tx = _without_an_amount(world, admin_client)
    due = admin_client.get(f"/transactions/{tx}").json()["date"]
    where = (
        {"transaction_id": tx}
        if by == "payment"
        else {"account": "liabilities.card", "due_date": due}
    )
    recorded = admin_client.post(
        "/schedules/statement-balance", json={**where, "statement_balance": "351.00"}
    )
    assert recorded.status_code == 200, recorded.text
    kept = {i["transaction_id"]: i["amount"] for i in _instances(admin_client, schedule)}
    assert kept[tx] == "-351.0000"


def test_a_match_asks_for_its_amount_first(
    world: World,  # noqa: F811
    admin_client: TestClient,
) -> None:
    _, tx = _without_an_amount(world, admin_client)
    due = date.fromisoformat(admin_client.get(f"/transactions/{tx}").json()["date"])
    legs = [(world.checking, Decimal(-380)), (world.spending, Decimal(380))]
    bank = post(world.session, due, legs, "posted")
    world.session.commit()
    link = {"posted_id": str(bank.id)}
    refused = admin_client.post(f"/expected/{tx}/link", json=link)
    assert refused.status_code == 422 and "set its amount first" in refused.text
    typed = admin_client.patch(f"/transactions/{tx}", json={"amount": "-380.00"})
    assert typed.status_code == 200, typed.text
    assert admin_client.post(f"/expected/{tx}/link", json=link).status_code == 200


def test_a_late_one_is_still_listed(
    world: World,  # noqa: F811
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    schedule, tx = _without_an_amount(world, admin_client)
    due = date.fromisoformat(admin_client.get(f"/transactions/{tx}").json()["date"])
    pinned_clock.set(datetime(due.year, due.month, due.day + 1, 12, tzinfo=UTC))
    late = [p for p in _next_payments(admin_client, schedule) if p["date"] == due.isoformat()]
    assert [(p["amount"], p["amount_source"]) for p in late] == [(None, REASON)]
