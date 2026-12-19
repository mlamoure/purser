"""Award and lot names are the person's to set (#1343, decision 337):
PATCH /awards/{id} and PATCH /lots/{id} take `plan`, say where the name came
from (`plan_source`), are audited, and a later capture keeps the name while
still matching the award or lot. Synthetic fixtures only."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db
from purser.models import AuditLog, Event, Lot
from tests.conftest import now, today
from tests.test_lots_api import ROWS, _as_of, _body, _commit, _headers, broker  # noqa: F401


def _award_capture(captured_at: str, plan: str = "Synthetic Grant Plan") -> dict:
    return {
        "as_of": _as_of().isoformat(),
        "captured_at": captured_at,
        "completeness": "complete",
        "awards": [
            {
                "grant_ref": "GRANT-1",
                "symbol": "ACME",
                "granted_on": "2024-03-01",
                "granted_quantity": "40",
                "plan": plan,
                "schedule": [
                    {"vest_date": (today() + timedelta(days=200)).isoformat(), "quantity": "10"}
                ],
            }
        ],
    }


def _capture_awards(client: TestClient, account: str, body: dict) -> None:
    preview = client.post(f"/accounts/{account}/award-captures", json=body)
    assert preview.status_code == 200, preview.text
    done = client.post(
        f"/accounts/{account}/award-captures",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert done.status_code == 200, done.text


def _audit(action: str, entity_id: str) -> list[dict]:
    with db.get_sessionmaker()() as s:
        return [
            r.before_after
            for r in s.execute(
                select(AuditLog)
                .where(AuditLog.action == action, AuditLog.entity_id == entity_id)
                .order_by(AuditLog.at, AuditLog.seq)
            ).scalars()
        ]


def test_an_awards_name_is_the_persons_and_a_capture_keeps_it(
    admin_client: TestClient,
    broker: str,  # noqa: F811
) -> None:
    writer = _headers(admin_client, ["read", "write"])
    _capture_awards(admin_client, broker, _award_capture(now().isoformat()))
    [award] = admin_client.get(f"/accounts/{broker}/awards").json()["awards"]
    assert (award["plan"], award["plan_source"]) == ("Synthetic Grant Plan", "capture")
    assert award["created_at"]

    resp = admin_client.patch(
        f"/awards/{award['id']}", json={"plan": "  Signing grant "}, headers=writer
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["plan"], resp.json()["plan_source"]) == ("Signing grant", "person")
    assert resp.json()["granted_quantity"] == "40.0000000000"
    [row] = _audit("award.update", award["id"])
    assert row["before"]["plan"] == "set" and row["after"]["plan"] == "set"

    # The broker's next capture, still carrying its own plan name, keeps the
    # person's name and changes nothing else.
    later = (now() + timedelta(minutes=5)).isoformat()
    _capture_awards(admin_client, broker, _award_capture(later))
    [kept] = admin_client.get(f"/accounts/{broker}/awards").json()["awards"]
    assert (kept["id"], kept["plan"], kept["plan_source"]) == (
        award["id"],
        "Signing grant",
        "person",
    )

    # Cleared, it stays the person's (no name), and an oversized name is refused.
    cleared = admin_client.patch(f"/awards/{award['id']}", json={"plan": None}, headers=writer)
    assert (cleared.json()["plan"], cleared.json()["plan_source"]) == (None, "person")
    long = admin_client.patch(f"/awards/{award['id']}", json={"plan": "x" * 201}, headers=writer)
    assert long.status_code == 422


def test_a_lots_label_is_the_persons_and_the_capture_still_matches_it(
    admin_client: TestClient,
    broker: str,  # noqa: F811
) -> None:
    writer = _headers(admin_client, ["read", "write"])
    natural = {
        "acquired_on": "2022-05-02",
        "ordinal": 1,
        "quantity": "2",
        "basis_per_share": "90",
        "plan": "Dividend reinvestment",
        "acquisition": "drip",
    }
    rows = [*ROWS, natural]
    _commit(admin_client, broker, _body("ACME", rows), writer)
    [position] = admin_client.get(f"/accounts/{broker}/positions").json()
    page = admin_client.get(f"/positions/{position['id']}/lots").json()["lots"]
    by_ref = {lot["external_ref"]: lot for lot in page}
    lot_a = by_ref["LOT-A"]
    lot_n = by_ref[None]
    assert (lot_a["plan"], lot_a["plan_source"]) == ("Monthly purchase", "capture")

    # A name alone leaves the basis as it was.
    resp = admin_client.patch(
        f"/lots/{lot_a['id']}", json={"plan": "Employee purchase plan"}, headers=writer
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["plan"], resp.json()["plan_source"]) == ("Employee purchase plan", "person")
    assert resp.json()["basis_per_share"] == lot_a["basis_per_share"]
    resp = admin_client.patch(
        f"/lots/{lot_n['id']}",
        json={"plan": "Reinvested", "note": "what I call it"},
        headers=writer,
    )
    assert resp.status_code == 200, resp.text
    # The note of a name-only change is kept in its audit row, and the
    # position's webhook subscribers hear of the change.
    assert _audit("lot.plan", lot_n["id"])[0]["after"]["note"] == "what I call it"
    with db.get_sessionmaker()() as s:
        changes = [
            e.payload
            for e in s.execute(
                select(Event).where(
                    Event.type == "position.updated", Event.entity_id == position["id"]
                )
            ).scalars()
            if e.payload.get("change") == "lot_plan"
        ]
    assert {c["lot_id"] for c in changes} == {lot_a["id"], lot_n["id"]}
    assert _audit("lot.plan", lot_a["id"])[0]["after"] == {
        "plan": "set",
        "plan_set_by_person": True,
        "note": None,
    }

    # The broker captures the same lots again, with its own labels: every lot
    # matches (by reference, or by date, plan and ordinal), nothing new is
    # adopted and the person's labels stay.
    again = _body("ACME", rows, captured_at=(now() + timedelta(minutes=5)).isoformat())
    preview = admin_client.post(f"/accounts/{broker}/lot-captures", json=again, headers=writer)
    assert preview.status_code == 200, preview.text
    assert preview.json()["conflicts"] == 0
    assert preview.json()["symbols"][0]["changes"] == []
    _commit(admin_client, broker, again, writer)
    page = admin_client.get(f"/positions/{position['id']}/lots").json()["lots"]
    labels = {lot["id"]: (lot["plan"], lot["plan_source"]) for lot in page}
    assert len(page) == 4
    assert labels[lot_a["id"]] == ("Employee purchase plan", "person")
    assert labels[lot_n["id"]] == ("Reinvested", "person")

    # A sale drew on lot A: its basis is locked, its name is not.
    sold = admin_client.post(
        f"/positions/{position['id']}/events",
        json={
            "kind": "sell",
            "occurred_on": today().isoformat(),
            "quantity": "1",
            "price": "150",
            "proceeds_to": "none",
            "lots": [{"external_ref": "LOT-A", "quantity": "1"}],
        },
        headers=writer,
    )
    assert sold.status_code == 201, sold.text
    renamed = admin_client.patch(f"/lots/{lot_a['id']}", json={"plan": "ESPP"}, headers=writer)
    assert renamed.status_code == 200 and renamed.json()["plan"] == "ESPP"
    locked = admin_client.patch(
        f"/lots/{lot_a['id']}", json={"basis_per_share": "1"}, headers=writer
    )
    assert locked.status_code == 422

    # The capture identity never moved; only the label did.
    with db.get_sessionmaker()() as s:
        stored = s.get(Lot, lot_a["id"])
        assert stored is not None and stored.plan == "ESPP" and stored.plan_bidx is not None
