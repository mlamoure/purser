"""A receiver that stops answering (#1021).

The admin pass tries one delivery per webhook per pass once its receiver
stops answering, so the rest of its rows wait. A row still undelivered a day
after it was queued is given up (failed), so a receiver that comes back gets
the last day's events, never a day-old burst, and the webhook says since when
its receiver has not accepted anything and how many deliveries were given up.
"""

import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from purser import webhooks
from tests.test_webhook_filters import _REAL_CLIENT, _book, _cycle, _due_now, _row, _subscribe


class Receiver:
    """Answers 200 while ``up``; otherwise nothing answers (a refused
    connection)."""

    def __init__(self) -> None:
        self.up = True
        self.then_down = False  # stop answering after the next one accepted
        self.received: list[str] = []

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if not self.up:
                raise httpx.ConnectError("connection refused", request=request)
            self.received.append(json.loads(request.content)["entity_id"])
            if self.then_down:
                self.up = False
            return httpx.Response(200)

        return httpx.MockTransport(handler)


@pytest.fixture
def receiver(monkeypatch: pytest.MonkeyPatch) -> Receiver:
    found = Receiver()
    monkeypatch.setattr(
        httpx, "Client", lambda *a, **k: _REAL_CLIENT(*a, **{**k, "transport": found.transport()})
    )
    return found


def _age(engine: Engine, subscription_id: str, hours: int) -> None:
    """Make every row of the webhook ``hours`` older, as time passing would."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET created_at = created_at - make_interval(hours => :h)"
                " WHERE subscription_id = :s"
            ),
            {"h": hours, "s": uuid.UUID(subscription_id)},
        )


def _statuses(engine: Engine, subscription_id: str) -> dict[str, int]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT status, count(*) FROM webhook_deliveries WHERE subscription_id = :s"
                " GROUP BY status"
            ),
            {"s": uuid.UUID(subscription_id)},
        ).all()
    return {status: int(n) for status, n in rows}


def _shown(client: TestClient, subscription_id: str) -> dict[str, Any]:
    [row] = [w for w in client.get("/webhooks").json() if w["id"] == subscription_id]
    return dict(row)


def test_a_receiver_that_returns_gets_the_last_day_not_a_day_old_burst(
    admin_client: TestClient, receiver: Receiver, migrated_engine: Engine
) -> None:
    _book(admin_client)
    sub = _subscribe(admin_client)
    receiver.up = False
    old = [_row(admin_client, f"-{n}.00") for n in range(1, 5)]
    for _ in range(3):  # one attempt a pass: the rest of the backlog waits
        _due_now(migrated_engine)
        _cycle(admin_client)
    assert _statuses(migrated_engine, sub["id"]) == {"pending": 4}
    _age(migrated_engine, sub["id"], hours=25)
    recent = _row(admin_client, "-9.00")

    receiver.up = True
    _due_now(migrated_engine)
    stats = _cycle(admin_client)

    assert receiver.received == [recent]  # never the day-old ones
    assert stats["failed"] == len(old)  # given up, and counted
    assert _statuses(migrated_engine, sub["id"]) == {"failed": 4, "delivered": 1}


def test_the_webhook_says_since_when_its_receiver_has_not_answered(
    admin_client: TestClient, receiver: Receiver, migrated_engine: Engine
) -> None:
    _book(admin_client)
    sub = _subscribe(admin_client)
    _row(admin_client, "-1.00")
    _cycle(admin_client)
    fine = _shown(admin_client, sub["id"])
    assert fine["failing_since"] is None and fine["given_up"] == 0

    receiver.up = False
    _row(admin_client, "-2.00")
    _row(admin_client, "-3.00")
    _cycle(admin_client)
    down = _shown(admin_client, sub["id"])
    assert down["failing_since"] is not None
    assert down["given_up"] == 0

    _age(migrated_engine, sub["id"], hours=25)
    _cycle(admin_client)
    gone = _shown(admin_client, sub["id"])
    assert gone["given_up"] == 2
    assert gone["failing_since"] is not None

    # It answers again: the row says so, and the count starts over.
    receiver.up = True
    _row(admin_client, "-4.00")
    _cycle(admin_client)
    back = _shown(admin_client, sub["id"])
    assert back["failing_since"] is None and back["given_up"] == 0


def test_a_receiver_that_stops_inside_one_batch_is_shown_failing(
    admin_client: TestClient, receiver: Receiver, migrated_engine: Engine
) -> None:
    """Rows queued by one fan-out share their queue time: the first is
    accepted, then the receiver stops (#1021 review)."""
    _book(admin_client)
    sub = _subscribe(admin_client)
    for n in range(1, 4):
        _row(admin_client, f"-{n}.00")
    receiver.then_down = True
    _cycle(admin_client)  # one fan-out queues all three
    assert len(receiver.received) == 1
    down = _shown(admin_client, sub["id"])
    assert down["failing_since"] is not None and down["given_up"] == 0

    _age(migrated_engine, sub["id"], hours=25)
    _cycle(admin_client)
    assert _shown(admin_client, sub["id"])["given_up"] == 2


def test_a_new_webhook_with_nothing_sent_is_not_failing(
    admin_client: TestClient, receiver: Receiver
) -> None:
    sub = _subscribe(admin_client)
    shown = _shown(admin_client, sub["id"])
    assert shown["failing_since"] is None and shown["given_up"] == 0


def test_a_row_that_cannot_be_read_keeps_its_own_rule(
    admin_client: TestClient, receiver: Receiver, migrated_engine: Engine
) -> None:
    """A row already counted as unreadable is passed by its own audited rule
    (#757, a day and five attempts), not by its age."""
    _book(admin_client)
    sub = _subscribe(admin_client)
    receiver.up = False
    _row(admin_client, "-1.00")
    _cycle(admin_client)
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET unreadable_since = now() WHERE subscription_id = :s"
            ),
            {"s": uuid.UUID(sub["id"])},
        )
    _age(migrated_engine, sub["id"], hours=25)
    with purser.db.get_sessionmaker()() as session:
        assert webhooks.give_up_stale(session) == 0
        session.commit()
    assert _statuses(migrated_engine, sub["id"]) == {"pending": 1}
