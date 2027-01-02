"""An accepted detected schedule is declared, not inferred (issue #709, DESIGN
decision 144, amending 108).

A pattern Purser found is a suggestion until a person accepts it. From then on
its rule is what the person accepted: a fixed amount and a fixed date are known,
exactly as on a schedule typed in, so the matcher's certain tier settles a bank
row that agrees with them. An estimated amount stays an estimate; a date is one
only when the schedule's timing varies (#1901).
``source = detected`` is provenance only.

Synthetic data only; occurrences materialize from the test clock's today.
"""

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.conftest import today
from tests.test_matching import _imported

PAYEE = "Example Streaming"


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


def _accepted_detected(client: TestClient, engine: Engine, **fields: Any) -> dict[str, Any]:
    """A schedule as accepting a detected suggestion leaves it: active, with
    ``source = detected`` (#347)."""
    body: dict[str, Any] = {
        "account": "assets.checking",
        "category": "expenses.streaming",
        "rrule": "FREQ=MONTHLY",
        "dtstart": today().isoformat(),
        "amount": "-212.50",
        "payee": PAYEE,
        **fields,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE schedules SET source = 'detected' WHERE id = :id"),
            {"id": resp.json()["id"]},
        )
    detail = client.get(f"/schedules/{resp.json()['id']}").json()
    assert detail["source"] == "detected"
    return dict(detail)


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/matching/run")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def test_a_fixed_amount_and_date_are_known_and_settle_on_their_own(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    schedule = _accepted_detected(client, migrated_engine)
    instance = schedule["instances"][0]
    certainty = instance["certainty"]
    assert (certainty["amount"]["state"], certainty["date"]["state"]) == (
        "confirmed",
        "confirmed",
    )
    assert certainty["amount"]["source"] == "fixed"

    due = date.fromisoformat(instance["date"])
    _imported(
        client, migrated_engine, "assets.checking", "-212.50", due + timedelta(days=1), payee=PAYEE
    )
    stats = _run(client)
    assert (stats["auto_matched"], stats["proposed"]) == (1, 0), stats
    assert client.get("/suggestions", params={"kind": "match"}).json() == []


def test_an_estimated_amount_settles_a_changed_amount(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    schedule = _accepted_detected(
        client, migrated_engine, amount_type="estimated", estimate_basis="rolling_avg_3"
    )
    instance = schedule["instances"][0]
    assert instance["certainty"]["amount"]["state"] == "estimated"
    assert instance["certainty"]["date"]["state"] == "confirmed"

    # A cent off the estimate: an estimated schedule starts at ``any``
    # (decision 197), so its own path settles it; the auto tier never
    # settles an estimate.
    _imported(
        client,
        migrated_engine,
        "assets.checking",
        "-212.51",
        date.fromisoformat(instance["date"]),
        payee=PAYEE,
    )
    stats = _run(client)
    assert (stats["auto_matched"], stats["rule_confirmed"], stats["proposed"]) == (0, 1, 0), stats


def test_a_changed_amount_still_asks_and_date_type_decides_nothing(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    schedule = _accepted_detected(client, migrated_engine, date_type="estimated")
    instance = schedule["instances"][0]
    assert instance["certainty"]["date"]["state"] == "confirmed"
    _imported(
        client,
        migrated_engine,
        "assets.checking",
        "-212.51",  # not exact: the amount match would settle an exact one (#1047)
        date.fromisoformat(instance["date"]),
        payee=PAYEE,
    )
    assert _run(client)["proposed"] == 1
