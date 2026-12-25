"""A proposal whose entry is no longer open is withdrawn (issue #1646).

Pausing or ending a schedule, or moving its dates, voids its planned entries.
A proposal left on one has no card anybody can answer, and it holds the bank
row against every other entry until a pass withdraws it. Synthetic data only.
"""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser.models import AuditLog
from tests.conftest import today
from tests.test_amount_option import (
    NEW,
    OLD,
    _charge,
    _match_cards,
    _run,
    _schedule,
    seeded,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("seeded")


def _post(client: TestClient, path: str, **body: Any) -> dict[str, Any]:
    resp = client.post(path, json=body)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _pause(client: TestClient, schedule: dict[str, Any]) -> None:
    _post(client, f"/schedules/{schedule['id']}/pause")


def _end(client: TestClient, schedule: dict[str, Any]) -> None:
    _post(client, f"/schedules/{schedule['id']}/end")


def _move(client: TestClient, schedule: dict[str, Any]) -> None:
    later = (today() + timedelta(days=25)).isoformat()
    resp = client.patch(f"/schedules/{schedule['id']}", json={"dtstart": later})
    assert resp.status_code == 200, resp.text


CLOSES = pytest.mark.parametrize("close", [_pause, _end, _move])


def _live(engine: Engine) -> list[tuple[str, str, str]]:
    """``(entry, bank row, state)`` of every live match."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT expected_id::text, posted_id::text, state FROM matches "
                "WHERE state IN ('proposed', 'confirmed')"
            )
        )
        return [(r[0], r[1], r[2]) for r in rows]


def _first(schedule: dict[str, Any]) -> str:
    return str(schedule["instances"][0]["transaction_id"])


def _proposed(client: TestClient, engine: Engine) -> tuple[dict[str, Any], str]:
    """A schedule with an open proposal: its payment came at another amount."""
    schedule = _schedule(client)
    row = _charge(client, engine, schedule, 0, NEW)
    _run(client)
    assert _live(engine) == [(_first(schedule), row, "proposed")]
    return schedule, row


@CLOSES
def test_another_schedule_matches_the_bank_row(
    client: TestClient,
    migrated_engine: Engine,
    close: Callable[[TestClient, dict[str, Any]], None],
) -> None:
    schedule, row = _proposed(client, migrated_engine)
    close(client, schedule)
    other = _schedule(client, amount=NEW)
    _run(client)
    assert _live(migrated_engine) == [(_first(other), row, "confirmed")]
    assert _match_cards(client) == []
    with Session(migrated_engine) as session:
        audit = session.scalars(select(AuditLog).where(AuditLog.action == "match.rescind")).one()
        after = (audit.before_after or {})["after"]
    assert (after["expected_id"], after["posted_id"]) == (_first(schedule), row)
    assert after["reason"] == "entry_not_open"


@CLOSES
def test_a_person_matches_the_bank_row_by_hand(
    client: TestClient,
    migrated_engine: Engine,
    close: Callable[[TestClient, dict[str, Any]], None],
) -> None:
    schedule, row = _proposed(client, migrated_engine)
    close(client, schedule)
    _run(client)
    assert _live(migrated_engine) == []
    other = _schedule(client, amount="-240.00", payee="Corner Shop")
    _post(client, f"/expected/{_first(other)}/link", posted_id=row)
    assert _live(migrated_engine) == [(_first(other), row, "confirmed")]


def test_a_resumed_schedule_gets_its_own_payment_back(
    client: TestClient, migrated_engine: Engine
) -> None:
    schedule, row = _proposed(client, migrated_engine)
    _pause(client, schedule)
    _post(client, f"/schedules/{schedule['id']}/resume")
    _run(client)
    again = _first(client.get(f"/schedules/{schedule['id']}").json())
    assert again != _first(schedule)
    assert _live(migrated_engine) == [(again, row, "proposed")]
    (card,) = _match_cards(client)
    _post(client, f"/suggestions/{card['id']}/decide", decision="accept")
    assert _live(migrated_engine) == [(again, row, "confirmed")]


def test_a_proposal_on_an_open_entry_stays(client: TestClient, migrated_engine: Engine) -> None:
    schedule, row = _proposed(client, migrated_engine)
    _run(client)
    assert _live(migrated_engine) == [(_first(schedule), row, "proposed")]
    assert len(_match_cards(client)) == 1


def test_a_returned_proposal_on_an_open_entry_stays(
    client: TestClient, migrated_engine: Engine
) -> None:
    schedule = _schedule(client)
    row = _charge(client, migrated_engine, schedule, 0, OLD)
    _run(client)
    with migrated_engine.connect() as conn:
        match_id = conn.execute(text("SELECT id::text FROM matches")).scalar_one()
    _post(client, f"/matching/{match_id}/review")
    ((entry, held, state),) = _live(migrated_engine)
    assert (held, state) == (row, "proposed")
    _run(client)
    assert _live(migrated_engine) == [(entry, row, "proposed")]
    assert len(_match_cards(client)) == 1
