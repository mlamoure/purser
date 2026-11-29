"""A fixed amount posting at a new price (issue #715, DESIGN decision 146).

A fixed-amount schedule's bank rows are matched whatever their amount (the
posted amount wins). What ``on_price_change`` adds: ``alert`` raises a
``kind='price_change'`` suggestion (and ``recurring.price_changed``) once the
latest charges agree on a new price; ``ask`` proposes a differing bank row for
review instead of confirming it; ``ignore`` does neither. What counts as
different, and how many charges must agree, are runtime settings.

Synthetic data only. Weekly schedules give several occurrences inside the
materialization horizon; occurrences start at the test clock's today.
"""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser.core import price_changes as core
from tests.conftest import today
from tests.test_matching import _imported

PAYEE = "Example Streaming"
OLD, NEW = "-15.99", "-17.99"


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for path, body in (
        ("/accounts", {"name": "Checking", "type": "checking", "path": "assets.checking"}),
        (
            "/categories",
            {"name": "Streaming", "type": "category_expense", "path": "expenses.streaming"},
        ),
    ):
        resp = admin_client.post(path, json=body)
        assert resp.status_code == 201, resp.text


def _schedule(client: TestClient, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "account": "assets.checking",
        "category": "expenses.streaming",
        "rrule": "FREQ=WEEKLY",
        "dtstart": today().isoformat(),
        "amount": OLD,
        "payee": PAYEE,
        **fields,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    return dict(client.get(f"/schedules/{resp.json()['id']}").json())


def _charge(
    client: TestClient, engine: Engine, schedule: dict[str, Any], i: int, amount: str
) -> str:
    on = date.fromisoformat(schedule["instances"][i]["date"])
    return _imported(client, engine, "assets.checking", amount, on, payee=PAYEE)


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/matching/run")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _cards(client: TestClient, status: str = "open") -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "price_change", "status": status})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _events(engine: Engine, type_: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM events WHERE type = :t"), {"t": type_}
            ).scalar_one()
        )


def _charges(
    client: TestClient, engine: Engine, amounts: list[str], **fields: Any
) -> dict[str, Any]:
    """A weekly schedule at OLD with one charge per occurrence, oldest first."""
    schedule = _schedule(client, **fields)
    for i, amount in enumerate(amounts):
        _charge(client, engine, schedule, i, amount)
    return schedule


# --------------------------------------------------------------------------
# The rule (pure)
# --------------------------------------------------------------------------


class TestTheRule:
    T = core.Threshold(min_amount=Decimal("1.00"), min_percent=Decimal("2"))

    def test_a_difference_counts_from_the_smaller_threshold(self) -> None:
        assert core.counts(Decimal("-9.99"), Decimal("-10.49"), self.T)  # 0.50 >= 0.1998
        assert core.counts(Decimal("-3000"), Decimal("-3025"), self.T)  # 25 >= 1.00
        assert not core.counts(Decimal("-20.00"), Decimal("-20.15"), self.T)  # 0.15 < 0.40
        assert not core.counts(Decimal("-15.99"), Decimal("-15.99"), self.T)

    def test_a_new_price_needs_agreeing_repeats_after_an_older_charge(self) -> None:
        c = core.Charge
        old, new = Decimal(OLD), Decimal(NEW)
        args = {"threshold": self.T, "confirm_after": 2}
        assert core.new_price(old, [c(new), c(new), c(old)], **args) == new
        assert core.new_price(old, [c(new), c(old), c(old)], **args) is None  # once
        assert core.new_price(old, [c(new), c(new)], **args) is None  # nothing older
        assert core.new_price(old, [c(new), c(new, known=True), c(old)], **args) is None
        assert core.new_price(old, [c(new), c(Decimal("-21.00")), c(old)], **args) is None
        assert core.new_price(old, [c(new), c(old)], threshold=self.T, confirm_after=1) == new


# --------------------------------------------------------------------------
# alert
# --------------------------------------------------------------------------


class TestAlert:
    def test_a_repeated_new_price_raises_a_card_and_an_event(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _charges(client, migrated_engine, [OLD, NEW, NEW])
        assert _run(client)["auto_matched"] == 3

        (card,) = _cards(client)
        draft = card["draft"]
        assert draft["schedule_id"] == schedule["id"]
        assert (Decimal(draft["from_amount"]), Decimal(draft["to_amount"])) == (
            Decimal(OLD),
            Decimal(NEW),
        )
        assert card["headline"] == (
            f"{PAYEE} on Checking: the price changed from -15.99 to -17.99 (the last 2 charges)"
        )
        assert _events(migrated_engine, "recurring.price_changed") == 1
        # Another pass changes nothing.
        _run(client)
        assert len(_cards(client)) == 1
        assert _events(migrated_engine, "recurring.price_changed") == 1

    def test_one_different_charge_is_only_a_variance(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _charges(client, migrated_engine, [OLD, NEW])
        _run(client)
        assert _cards(client) == []

    def test_cents_of_wobble_never_count(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _charges(client, migrated_engine, [OLD, "-16.09", "-16.09"])
        _run(client)
        assert _cards(client) == []

    def test_accepting_updates_the_schedule(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _charges(client, migrated_engine, [OLD, NEW, NEW])
        _run(client)
        (card,) = _cards(client)
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["schedule"]["id"] == schedule["id"]
        after = client.get(f"/schedules/{schedule['id']}").json()
        assert Decimal(after["amount"]) == Decimal(NEW)
        assert all(Decimal(i["amount"]) == Decimal(NEW) for i in after["instances"])
        assert _cards(client) == []
        _run(client)
        assert _cards(client) == []

    def test_dismissing_is_remembered_for_that_price(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _charges(client, migrated_engine, [OLD, NEW, NEW])
        _run(client)
        (card,) = _cards(client)
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        _run(client)
        assert _cards(client) == []

    def test_updating_the_amount_by_hand_withdraws_the_card(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _charges(client, migrated_engine, [OLD, NEW, NEW])
        _run(client)
        assert len(_cards(client)) == 1
        resp = client.patch(f"/schedules/{schedule['id']}", json={"amount": NEW})
        assert resp.status_code == 200, resp.text
        assert _cards(client) == []
        assert [c["status"] for c in _cards(client, status="withdrawn")] == ["withdrawn"]

    def test_an_overridden_occurrence_never_counts(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        # The person set the second occurrence to the new amount themselves.
        second = schedule["instances"][1]["transaction_id"]
        resp = client.patch(f"/transactions/{second}", json={"amount": NEW})
        assert resp.status_code == 200, resp.text
        for i, amount in enumerate([OLD, NEW, NEW]):
            _charge(client, migrated_engine, schedule, i, amount)
        _run(client)
        assert _cards(client) == []

    def test_ignore_raises_nothing(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _charges(client, migrated_engine, [OLD, NEW, NEW], on_price_change="ignore")
        assert _run(client)["auto_matched"] == 3
        assert _cards(client) == []


# --------------------------------------------------------------------------
# ask, and the offer after a confirm
# --------------------------------------------------------------------------


class TestAsk:
    def test_a_different_amount_waits_for_review_and_offers_the_update(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, on_price_change="ask")
        _charge(client, migrated_engine, schedule, 0, NEW)
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1), stats
        (card,) = client.get("/suggestions", params={"kind": "match"}).json()
        assert card["draft"]["reason"] == "price_changed"

        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        offer = resp.json()["price_change_offer"]
        assert offer["schedule_id"] == schedule["id"]
        assert (Decimal(offer["from_amount"]), Decimal(offer["to_amount"])) == (
            Decimal(OLD),
            Decimal(NEW),
        )

    def test_the_same_amount_is_still_matched(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, on_price_change="ask")
        _charge(client, migrated_engine, schedule, 0, OLD)
        assert _run(client)["auto_matched"] == 1


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


class TestSettings:
    def test_defaults_and_validation(self, seeded: None, client: TestClient) -> None:
        values = client.get("/config").json()["values"]
        assert (
            Decimal(values["price_change_min_amount"]),
            Decimal(values["price_change_min_percent"]),
            values["price_change_confirm_after"],
            values["price_change_default"],
        ) == (Decimal("1.00"), Decimal("2"), 2, "alert")
        for bad in (
            {"price_change_min_amount": "1.005"},
            {"price_change_min_percent": "0"},
            {"price_change_confirm_after": 7},
            {"price_change_default": "sometimes"},
        ):
            assert client.put("/config", json=bad).status_code == 422, bad

    def test_one_charge_alerts_when_set_to_one(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.put("/config", json={"price_change_confirm_after": 1})
        assert resp.status_code == 200, resp.text
        _charges(client, migrated_engine, [OLD, NEW])
        _run(client)
        assert len(_cards(client)) == 1

    def test_a_lower_threshold_catches_cents(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.put(
            "/config", json={"price_change_min_amount": "0.05", "price_change_min_percent": "0.1"}
        )
        assert resp.status_code == 200, resp.text
        assert Decimal(resp.json()["values"]["price_change_min_amount"]) == Decimal("0.05")
        _charges(client, migrated_engine, [OLD, "-16.09", "-16.09"])
        _run(client)
        assert len(_cards(client)) == 1

    def test_new_schedules_take_the_default(self, seeded: None, client: TestClient) -> None:
        assert client.put("/config", json={"price_change_default": "ignore"}).status_code == 200
        assert _schedule(client)["on_price_change"] == "ignore"
        assert _schedule(client, on_price_change="ask", payee="Other")["on_price_change"] == "ask"
