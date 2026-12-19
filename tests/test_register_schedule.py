# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A register row names the schedule it belongs to (#1485, decision 411): an
occurrence its own schedule, a bank row the schedule whose occurrence a
confirmed match of it settled, through the correction the settlement made.

Synthetic data only.
"""

import uuid
from typing import Any

from fastapi.testclient import TestClient

from tests.test_hand_entry_settlement import CHECKING
from tests.test_schedule_lines import (  # noqa: F401 (fixture re-export)
    _feed,
    _head,
    _match,
    _occurrence,
    _paycheck,
    seeded,
)


def _listed(client: TestClient, tx_id: str) -> dict[str, Any]:
    resp = client.get(
        "/transactions",
        params={"account": CHECKING, "status": ["expected", "pending", "posted"], "limit": 200},
    )
    assert resp.status_code == 200, resp.text
    (row,) = [r for r in resp.json()["items"] if r["id"] == tx_id]
    return row


def test_an_occurrence_and_the_bank_row_that_paid_it_name_the_schedule(
    seeded: None, client: TestClient
) -> None:
    schedule = _paycheck(client, lines=None, amount="2500.00", rrule="FREQ=WEEKLY;INTERVAL=2")
    occurrence = _occurrence(client, schedule["id"])
    expected = {"id": schedule["id"], "name": "Acme Payroll", "cadence": "every 2 weeks"}
    assert _listed(client, occurrence)["schedule"] == expected

    bank = _feed()
    assert _listed(client, bank)["schedule"] is None
    _match(client, occurrence, bank)
    # The schedule's category corrected the bank row: its head names it.
    # The bank line keeps its public id through that correction.
    assert _head(bank) != bank
    row = _listed(client, bank)
    assert row["schedule_id"] is None
    assert row["schedule"] == expected


def test_a_proposed_match_names_no_schedule_yet(seeded: None, client: TestClient) -> None:
    from purser.models import Match
    from tests.test_schedule_lines import _session

    schedule = _paycheck(client, lines=None, amount="2500.00")
    occurrence = _occurrence(client, schedule["id"])
    bank = _feed()
    with _session() as session:
        session.add(
            Match(
                expected_id=uuid.UUID(occurrence),
                posted_id=uuid.UUID(bank),
                score=0.9,
                state="proposed",
            )
        )
        session.commit()
    assert _listed(client, bank)["schedule"] is None
