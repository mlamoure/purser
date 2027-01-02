"""What a schedule's form sends over REST, and what is then stored (#1900,
#1927): a save that changes nothing keeps every schedule as it is, the closing
day can be added to any card payment and cleared, and a 2027.1.0 app's save is
stored as the choice it means. Synthetic data only.
"""

import itertools
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from purser import schedules as service
from purser.amount_choice import OLD_PAYMENT_AMOUNTS, Settings
from purser.core.cycles import LATER_ESTIMATES
from purser.match_criteria import Form, resolve, unsaved
from purser.models import Schedule
from tests.conftest import PinnedClock
from tests.test_schedule_figures import Setting, World, settings, world

__all__ = ["world"]

CHECKING = "assets.checking"
CARD = "liabilities.card"
# What a schedule stores about its amount, and how it reads.
STORED = (
    "amount_type",
    "amount",
    "estimate_basis",
    "payment_amount",
    "later_estimate",
    "later_window",
    "amount_from",
    "estimate_from",
    "estimate_count",
    "statement_close_day",
)


def _stored_settings() -> Iterator[Setting]:
    """Every combination of the settings; past payments are not stored."""
    return (s for s in settings() if not s.payments and not s.empty_card)


def _form(client: TestClient, schedule: dict[str, Any]) -> dict[str, Any]:
    params = {"schedule_id": schedule["id"]}
    if schedule["counterparty_account_id"]:
        params["counterparty_account"] = schedule["counterparty_account_id"]
    resp = client.get("/schedules/amount-form", params=params)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def form_body(form: dict[str, Any], **typed: Any) -> dict[str, Any]:
    """What the web form sends (``amountBody`` in ``AmountFields.tsx``) as it
    opened, with ``typed`` over the values it shows."""
    values = form["values"] | typed
    choices = form["amount_from"]["choices"]
    amount = next(c for c in choices if c["value"] == values["amount_from"])
    fields = list(amount["fields"])
    if amount["estimate_from_when_amount_empty"] and values["amount"]:
        fields.remove("estimate_from")
    body: dict[str, Any] = {"amount_from": amount["value"]}
    if "estimate_from" in fields:
        asks_day = "statement_close_day" in fields
        day = (values if asks_day else form["values"])["statement_close_day"]
        listed = amount["estimate_choices"]
        if day is None:
            listed = amount.get("estimate_choices_without_close_day") or listed
        by_value = {e["value"]: e for e in listed}
        estimate = by_value.get(values["estimate_from"]) or by_value["average"]
        body["estimate_from"] = estimate["value"]
        fields += estimate["fields"]
        if "estimate_count" in fields:
            body["estimate_count"] = values["estimate_count"] or estimate["count_default"]
    if "amount" in fields or "first_amount" in fields:
        body["amount"] = values["amount"]
    if values["statement_close_day"] != form["values"]["statement_close_day"]:
        assert "statement_close_day" in fields
        body["statement_close_day"] = values["statement_close_day"]
    return body


def as_the_form(client: TestClient, schedule: dict[str, Any]) -> dict[str, Any]:
    return form_body(_form(client, schedule))


def as_a_released_app(client: TestClient, schedule: dict[str, Any]) -> dict[str, Any]:
    """An edit as Purser 2027.1.0's apps send one."""
    estimated = schedule["amount_type"] == "estimated"
    body = {
        "amount_type": schedule["amount_type"],
        "amount": schedule["amount"],
        "estimate_basis": (schedule["estimate_basis"] or "rolling_avg_3") if estimated else None,
        "date_type": schedule["date_type"],
        "amount_match": schedule["amount_match"],
        "match_days": schedule["match_days"],
        "autopost_policy": schedule["autopost_policy"],
    }
    if schedule["payment_amount"]:
        later = schedule["later_estimate"] or "statement_average"
        body |= {"payment_amount": schedule["payment_amount"], "later_estimate": later}
        if later != "none":
            body["later_window"] = schedule["later_window"] or 6
    return body


def _planned(client: TestClient, sid: str) -> list[tuple[str, str]]:
    rows = client.get(f"/schedules/{sid}").json()["instances"]
    return [(row["date"], row["amount"]) for row in rows if row["status"] == "expected"]


def _saved(world: World, client: TestClient, setting: Setting) -> dict[str, Any]:
    world.session.execute(text("UPDATE schedules SET status = 'ended'"))
    schedule = world.schedule(setting)
    service.materialize_schedule(world.session, schedule)
    world.session.commit()
    return dict(client.get(f"/schedules/{schedule.id}").json())


@pytest.mark.timeout(600)  # every stored combination, each saved over REST
@pytest.mark.parametrize("edit", [as_the_form, as_a_released_app])
def test_an_unchanged_save_keeps_what_is_stored(
    world: World,
    client: TestClient,
    edit: Callable[[TestClient, dict[str, Any]], dict[str, Any]],
) -> None:
    moved: dict[str, Any] = {}
    for setting in _stored_settings():
        before = _saved(world, client, setting)
        rows = _planned(client, before["id"])
        sent = edit(client, before)
        resp = client.patch(f"/schedules/{before['id']}", json=sent)
        assert resp.status_code == 200, (setting.key, sent, resp.text)
        after = resp.json()
        # The apps fill in a default the schedule leaves to the server.
        alike = {"later_estimate": "statement_average", "later_window": 6}
        found = {
            key: (before[key], after[key])
            for key in STORED
            if before[key] != after[key]
            and not (before[key] is None and after[key] == alike.get(key))
        }
        if found or _planned(client, before["id"]) != rows:
            moved[setting.key] = (sent, found, rows, _planned(client, before["id"]))
    assert moved == {}


def _old_names(setting: Setting) -> dict[str, Any]:
    """The combination as a 2027.1.0 app's form saves it."""
    body = {"amount_type": setting.amount_type, "amount": setting.amount}
    if setting.amount_type == "estimated":
        body["estimate_basis"] = setting.basis
    if setting.payment is not None:
        body |= {"payment_amount": setting.payment, "later_estimate": setting.later}
        if setting.window is not None:
            body["later_window"] = setting.window
    return body


@pytest.mark.timeout(600)
@pytest.mark.parametrize("way", ["create", "update"])
def test_a_released_app_saves_the_choice_its_settings_mean(
    world: World, client: TestClient, way: str
) -> None:
    """A 2027.1.0 app can still send each combination 0168 converted."""
    other = {"bill": None, "loan": "liabilities.loan", "savings": "assets.savings", "card": CARD}
    moved: dict[str, Any] = {}
    for setting in _stored_settings():
        world.card.statement_close_day = setting.close_day
        world.session.execute(text("UPDATE schedules SET status = 'ended'"))
        world.session.commit()
        rule: dict[str, Any] = {
            "account": CHECKING,
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=28",
            **({"counterparty_account": other[setting.to]} if other[setting.to] else {}),
            **({} if other[setting.to] else {"payee": "Example Water"}),
        }
        sent = _old_names(setting)
        if way == "create":
            if setting.to == "card" and setting.close_day and setting.payment is None:
                continue  # a new estimate then pays the statement (#674)
            resp = client.post("/schedules", json=rule | sent)
        else:
            first = {"amount_type": "fixed", "amount": "-1.00"}
            made = client.post("/schedules", json=rule | first).json()
            resp = client.patch(f"/schedules/{made['id']}", json=sent)
        assert resp.status_code in (200, 201), (setting.key, resp.text)
        world.session.expire_all()
        found = Settings.of(world.session.get_one(Schedule, uuid.UUID(resp.json()["id"])))
        if way == "update" and setting.amount is None:
            found = replace(found, amount=None)  # an app cannot clear it, only change it
            if setting.payment == "minimum_due":
                continue
        if found != setting.stored:
            moved[setting.key] = (found, setting.stored)
    assert moved == {}


def test_spending_so_far_with_an_average_is_the_statement_balance(
    world: World, client: TestClient
) -> None:
    """A 2027.1.0 app can still save the pair; it reads back as the choice."""
    row = _card_payment(client, world, amount_from="statement_balance", statement_close_day=5)
    spending = {"payment_amount": "cycle_to_date", "later_estimate": "statement_average"}
    both = {**as_a_released_app(client, row), **spending}
    saved = client.patch(f"/schedules/{row['id']}", json=both).json()
    assert [saved[key] for key in ("payment_amount", "later_estimate", "amount_from")] == [
        "statement_balance",
        "statement_average",
        "statement_balance",
    ]
    assert _planned(client, row["id"]) == [("2026-03-28", "-351.0000"), ("2026-04-28", "-376.2220")]
    alone = {**both, "later_estimate": "none"}
    saved = client.patch(f"/schedules/{row['id']}", json=alone).json()
    assert (saved["payment_amount"], saved["estimate_from"]) == ("cycle_to_date", "none")


@pytest.mark.timeout(600)
def test_a_released_app_previews_the_choice_it_saves(world: World, client: TestClient) -> None:
    """Each pair a 2027.1.0 app's form offers on a saved card payment, read by
    the preview as the save then stores it (#1931)."""
    balance = Setting("card", "estimated", "counterparty_balance", None)
    starts = [
        replace(balance, amount=amount, close_day=day)
        for amount in (None, "-40.00")
        for day in (None, 5)
    ] + [
        Setting("card", "estimated", "rolling_avg_3", "-40.00", "statement_balance", later, None)
        for later in ("statement_average", "none")
    ]
    moved: dict[str, Any] = {}
    for start, payment, later in itertools.product(starts, OLD_PAYMENT_AMOUNTS, LATER_ESTIMATES):
        if start.amount is None and "fixed" in (payment, later):
            continue  # the form asks for the amount first
        row = _saved(world, client, start)
        sent = as_a_released_app(client, row) | {"payment_amount": payment, "later_estimate": later}
        sent["later_window"] = None if later == "none" else 6
        shown = {key: value for key, value in sent.items() if key in Form.__annotations__}
        if shown["amount"] is not None:
            shown["amount"] = Decimal(shown["amount"])
        sid = uuid.UUID(row["id"])
        form = Form(CHECKING, row["rrule"], counterparty_account=CARD, schedule_id=sid, **shown)
        previewed = Settings.of(unsaved(form, resolve(world.session, form)))
        resp = client.patch(f"/schedules/{row['id']}", json=sent)
        assert resp.status_code == 200, (start.key, sent, resp.text)
        world.session.expire_all()
        saved = Settings.of(world.session.get_one(Schedule, sid))
        if previewed != saved:
            moved[f"{start.key} {payment} {later}"] = (previewed, saved)
    assert moved == {}


@pytest.mark.parametrize("amount", [None, "-40.00"])
def test_spending_so_far_without_a_closing_day_previews_no_amount(
    amount: str | None, world: World, client: TestClient
) -> None:
    """As a 2027.1.0 app shows it on a converted Current balance (#1931)."""
    row = _saved(
        world, client, Setting("card", "estimated", "counterparty_balance", amount, payments=5)
    )
    spending = {"payment_amount": "cycle_to_date", "later_estimate": "none"}
    body = as_a_released_app(client, row) | spending
    rule = {"schedule_id": row["id"], "rrule": row["rrule"], "dtstart": row["dtstart"]}
    accounts = {"account": CHECKING, "counterparty_account": CARD}
    unasked = ("date_type", "autopost_policy", "later_window")
    shown = {key: value for key, value in body.items() if key not in unasked}
    preview = client.post("/schedules/match-preview", json=rule | accounts | shown)
    assert preview.status_code == 200, preview.text
    assert preview.json()["expected_amount"] is None


def test_the_form_says_why_nothing_follows_the_next_payment(
    world: World, client: TestClient
) -> None:
    """The balance of a card with no closing day and no past payments."""
    older = {"amount_type": "estimated", "estimate_basis": "counterparty_balance"}
    row = _card_payment(client, world, **older)
    assert (row["amount_from"], row["estimate_from"]) == ("current_balance", "average")
    rule = {
        "account": CHECKING,
        "counterparty_account": CARD,
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=28",
        "schedule_id": row["id"],
    }
    body = form_body(_form(client, row))
    shown = [(p["amount"], p["amount_source"]) for p in _shown(client, rule, **body)]
    assert shown == [
        ("-401.0000", "401.00 owed today"),
        *[(None, "No past payments to estimate from")] * 2,
    ]
    # An amount it had is what the later payments take until there are some.
    row = _card_payment(client, world, **older, amount="-40.00")
    rule["schedule_id"] = row["id"]
    body = form_body(_form(client, row))
    assert body["amount"] == "40.0000"
    shown = [(p["amount"], p["amount_source"]) for p in _shown(client, rule, **body)]
    assert shown[1:] == [("-40.0000", "Amount until there are past payments")] * 2


@pytest.mark.timeout(600)
def test_clearing_the_closing_day_and_adding_it_again_keeps_every_choice(
    world: World, client: TestClient
) -> None:
    """What the form shows does not depend on the day (#1922)."""
    for setting in _stored_settings():
        if setting.to != "card":
            continue
        before = _saved(world, client, setting)
        days = (5, None) if setting.close_day is None else (None, 5)
        for day in days:
            sent = form_body(_form(client, before)) | {"statement_close_day": day}
            resp = client.patch(f"/schedules/{before['id']}", json=sent)
            assert resp.status_code == 200, (setting.key, resp.text)
            after = resp.json()
            assert after["statement_close_day"] == day
            assert [after[key] for key in STORED[:-1]] == [before[key] for key in STORED[:-1]]


@pytest.mark.timeout(600)
@pytest.mark.parametrize("has,typed", [(None, 5), (5, None)])
def test_the_closing_day_can_be_added_to_any_card_payment_and_cleared(
    world: World, client: TestClient, has: int | None, typed: int | None
) -> None:
    """What the form previews with the day typed is what saving stores."""
    bodies: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "as the form shows": lambda form: form_body(form, statement_close_day=typed),
        "as the form opened": lambda form: form_body(form) | {"statement_close_day": typed},
    }
    refused: dict[tuple[str, str], Any] = {}
    asked = 0
    for setting, (way, body) in itertools.product(_stored_settings(), bodies.items()):
        if setting.to != "card" or setting.close_day != has:
            continue
        before = _saved(world, client, setting)
        form = _form(client, before)
        choices = {c["value"]: c for c in form["amount_from"]["choices"]}
        if "statement_close_day" not in choices[form["values"]["amount_from"]]["fields"]:
            continue
        asked += 1
        sent = body(form)
        preview = client.post(
            "/schedules/next-payments",
            json={
                "account": CHECKING,
                "counterparty_account": CARD,
                "schedule_id": before["id"],
                "rrule": before["rrule"],
                "dtstart": before["dtstart"],
                **sent,
            },
        )
        resp = client.patch(f"/schedules/{before['id']}", json=sent)
        if (preview.status_code, resp.status_code) != (200, 200):
            refused[setting.key, way] = (sent, preview.text, resp.text)
            continue
        shown = [
            (p["date"], p["amount"]) for p in preview.json()["payments"] if p["amount"] is not None
        ]
        rows = _planned(client, before["id"])
        assert shown[: len(rows)] == rows[: len(shown)], (setting.key, sent)
    assert asked > 40
    assert refused == {}


def _card_payment(client: TestClient, world: World, **choice: Any) -> dict[str, Any]:
    world.session.commit()
    body = {
        "account": CHECKING,
        "counterparty_account": CARD,
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=28",
    }
    resp = client.post("/schedules", json={**body, **choice})
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def test_a_card_payment_typed_as_a_size_stays_money_out(world: World, client: TestClient) -> None:
    row = _card_payment(client, world, amount_from="fixed", amount="200.00")
    for size in ("200.00", "250.00"):
        resp = client.patch(
            f"/schedules/{row['id']}", json={"amount_from": "fixed", "amount": size}
        )
        assert resp.json()["amount"] == f"-{size}00"
        assert {amount for _, amount in _planned(client, row["id"])} == {f"-{size}00"}


def test_a_proposed_card_payment_stays_money_out(world: World, client: TestClient) -> None:
    row = _card_payment(client, world, amount_from="fixed", amount="200.00")
    change = {"amount_from": "fixed", "amount": "250.00", "propose": True}
    assert client.patch(f"/schedules/{row['id']}", json=change).status_code == 200
    [card] = client.get("/suggestions").json()
    amounts = [card["draft"][side]["amount"] for side in ("current", "proposed")]
    assert amounts == ["-200.0000", "-250.0000"]
    resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/schedules/{row['id']}").json()["amount"] == "-250.0000"


def test_an_amount_alone_previews_what_saving_it_gives(world: World, client: TestClient) -> None:
    """Without a choice beside it, an amount is stored as it is sent."""
    rule = {"account": CHECKING, "rrule": "FREQ=MONTHLY;BYMONTHDAY=28"}

    def shown(**body: Any) -> list[str]:
        resp = client.post("/schedules/next-payments", json={**rule, **body})
        assert resp.status_code == 200, resp.text
        return [p["amount"] for p in resp.json()["payments"]]

    world.session.commit()
    assert shown(amount="-50.00") == ["-50.0000"] * 3
    card = _card_payment(client, world, amount_from="fixed", amount="200.00")
    bill = client.post("/schedules", json={**rule, "payee": "Example Water", "amount": "-20.00"})
    for row, amount in ((bill.json(), "-50.00"), (card, "-260.00"), (card, "260.00")):
        other = {"counterparty_account": CARD} if row is card else {}
        previewed = shown(schedule_id=row["id"], amount=amount, **other)
        saved = client.patch(f"/schedules/{row['id']}", json={"amount": amount}).json()
        assert previewed == [saved["amount"]] * 3 == [f"{amount}00"] * 3


def _shown(client: TestClient, rule: dict[str, Any], **body: Any) -> list[dict[str, Any]]:
    resp = client.post("/schedules/next-payments", json={**rule, **body})
    assert resp.status_code == 200, resp.text
    return list(resp.json()["payments"])


@pytest.mark.parametrize(
    ("today", "close_day", "april"),
    [
        (4, 5, (None, "No estimate")),  # its statement has not begun
        (10, 9, ("0.0000", "0.00 charged so far")),  # begun, with nothing on it
    ],
)
def test_the_preview_keeps_a_planned_payment_that_has_no_figure(
    world: World,
    client: TestClient,
    pinned_clock: PinnedClock,
    today: int,
    close_day: int,
    april: tuple[str | None, str],
) -> None:
    """A saved schedule previews as an unsaved one does: a payment the new
    choice plans nothing for stays in its place, with the reason."""
    pinned_clock.set(datetime(2026, 3, today, 12, tzinfo=UTC))
    row = _card_payment(client, world, amount_from="fixed", amount="200.00")
    planned = [day for day, _ in _planned(client, row["id"])]
    assert planned == ["2026-03-28", "2026-04-28"]
    card = {"account": CHECKING, "counterparty_account": CARD, "statement_close_day": close_day}
    rule = {**card, "rrule": "FREQ=MONTHLY;BYMONTHDAY=28", "amount_from": "statement_balance"}
    shown = _shown(client, rule, estimate_from="none", schedule_id=row["id"])
    assert shown == _shown(client, rule, estimate_from="none")
    assert [p["date"] for p in shown] == [*planned, "2026-05-28"]
    assert [(p["amount"], p["amount_source"]) for p in shown[1:]] == [april, (None, "No estimate")]


def test_a_payment_without_a_figure_comes_before_a_later_one_a_person_set(
    world: World, client: TestClient
) -> None:
    world.session.commit()
    rule = {"account": CHECKING, "rrule": "FREQ=WEEKLY;BYDAY=MO"}
    bill = {**rule, "payee": "Example Water", "amount": "-20.00"}
    made = client.post("/schedules", json=bill).json()
    rows = client.get(f"/schedules/{made['id']}").json()["instances"]
    rows = sorted((r for r in rows if r["status"] == "expected"), key=lambda r: str(r["date"]))
    for later in rows[2:5]:
        url = f"/schedules/instances/{later['transaction_id']}/certainty"
        typed = {"state": "confirmed", "value": "-75.00", "source": "user", "note": "Called"}
        resp = client.patch(url, json={"amount": typed | {"as_of": "2026-03-10"}})
        assert resp.status_code == 200, resp.text
    shown = _shown(client, rule, amount_from="estimate", amount=None, schedule_id=made["id"])
    assert [(p["date"], p["amount"]) for p in shown] == [
        (rows[0]["date"], None),
        (rows[1]["date"], None),
        (rows[2]["date"], "-75.0000"),
    ]


@pytest.mark.parametrize(
    ("rrule", "dates"),
    [
        ("FREQ=WEEKLY;BYDAY=MO", ["2026-03-23", "2026-03-30", "2026-04-06"]),
        ("FREQ=DAILY;COUNT=1", ["2026-03-16"]),  # a one-time payment is still to be made
    ],
)
def test_a_late_payment_without_a_figure_previews_as_before_a_save(
    world: World, client: TestClient, pinned_clock: PinnedClock, rrule: str, dates: list[str]
) -> None:
    world.session.commit()
    rule = {"account": CHECKING, "rrule": rrule, "dtstart": "2026-03-16"}
    bill = {**rule, "payee": "Example Water", "amount": "-20.00"}
    made = client.post("/schedules", json=bill).json()
    assert _planned(client, made["id"])[0] == ("2026-03-16", "-20.0000")
    pinned_clock.set(datetime(2026, 3, 18, 12, tzinfo=UTC))
    for known in ({}, {"schedule_id": made["id"]}):
        shown = _shown(client, rule, amount_from="estimate", amount=None, **known)
        assert [(p["date"], p["amount"]) for p in shown] == [(day, None) for day in dates]
