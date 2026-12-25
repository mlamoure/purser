# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A register row names the schedule it belongs to (#1485, decision 411): an
occurrence its own schedule, a bank row the schedule whose occurrence a
confirmed match of it settled, through the correction the settlement made.

Synthetic data only.
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.conftest import today
from tests.test_hand_entry_settlement import CHECKING, SAVINGS
from tests.test_schedule_lines import (  # noqa: F401 (fixture re-export)
    BONUS,
    SALARY,
    TAXES,
    _balances,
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
        params={
            "account": CHECKING,
            "status": ["expected", "pending", "posted"],
            "include_voided": True,
            "limit": 200,
        },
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


# ---------------------------------------------------------------------------
# After an edit (#1604)
# ---------------------------------------------------------------------------


def _edit(client: TestClient, row: str, **change: str) -> dict[str, Any]:
    preview = client.post(f"/transactions/{row}/edit-preview", json=change)
    assert preview.status_code == 200, preview.text
    assert preview.json()["remove_matches"] == []
    resp = client.post(
        f"/transactions/{row}/edit-apply",
        json={
            **change,
            "preview_token": preview.json()["preview_token"],
            "retry_key": str(uuid.uuid4()),
        },
    )
    assert resp.status_code == 200, resp.text
    result: dict[str, Any] = resp.json()
    return result


def _paid(client: TestClient, how: str) -> tuple[dict[str, Any], str]:
    """A schedule and the posted row that paid its first occurrence: the
    occurrence itself, posted, or a bank row matched with it."""
    # Any amount settles an estimated one, so an amount edit keeps the match.
    schedule = _paycheck(client, lines=None, amount="2500.00", amount_type="estimated")
    occurrence = _occurrence(client, schedule["id"])
    if how == "matched":
        bank = _feed()
        _match(client, occurrence, bank)
        return schedule, bank
    resp = client.post(f"/transactions/{occurrence}/post")
    assert resp.status_code == 200, resp.text
    return schedule, occurrence


def _instances(client: TestClient, schedule_id: str) -> list[tuple[str, str]]:
    detail = client.get(f"/schedules/{schedule_id}").json()
    return [(i["transaction_id"], i["date"]) for i in detail["instances"]]


@pytest.mark.parametrize("how", ["posted", "matched"])
@pytest.mark.parametrize(
    "change", [{"amount": "2501.00"}, {"category": BONUS}, {"payee": "Renamed Payer"}]
)
def test_an_edited_row_still_names_the_schedule_it_paid(
    seeded: None, client: TestClient, how: str, change: dict[str, str]
) -> None:
    schedule, row = _paid(client, how)
    before = _listed(client, row)
    detail = client.get(f"/transactions/{row}").json()
    open_before = _instances(client, schedule["id"])
    assert before["schedule"]["id"] == schedule["id"]

    for edit in (change, {"payee": "Second Edit"}):
        _edit(client, row, **edit)
        assert _head(row) != row
        after = _listed(client, row)
        assert after["schedule"] == before["schedule"]
        assert after["schedule_id"] == before["schedule_id"]
        shown = client.get(f"/transactions/{row}").json()
        assert shown["schedule_id"] == detail["schedule_id"]
        # The occurrence stays paid: nothing reopens or is matched again.
        assert _instances(client, schedule["id"]) == open_before
        assert client.post("/matching/run").json()["auto_matched"] == 0


@pytest.mark.parametrize("how", ["posted", "matched"])
def test_undoing_an_edit_keeps_the_schedule(seeded: None, client: TestClient, how: str) -> None:
    _, row = _paid(client, how)
    before = _listed(client, row)
    edit = _edit(client, row, amount="2501.00")
    resp = client.post(f"/transactions/edits/{edit['edit_id']}/undo")
    assert resp.status_code == 200, resp.text
    after = _listed(client, row)
    assert Decimal(after["amount"]) == Decimal("2500.00")
    assert after["schedule"] == before["schedule"] is not None
    assert after["schedule_id"] == before["schedule_id"]


def test_a_void_names_no_schedule_and_its_restore_names_it_again(
    seeded: None, client: TestClient
) -> None:
    schedule, row = _paid(client, "posted")
    before = _listed(client, row)
    open_before = _instances(client, schedule["id"])
    assert client.post(f"/transactions/{row}/void").status_code == 200
    assert _listed(client, row)["schedule"] is None
    assert _instances(client, schedule["id"]) == open_before
    assert client.post(f"/transactions/{row}/restore").status_code == 200
    assert _listed(client, row)["schedule"] == before["schedule"] is not None


def test_a_category_change_in_place_keeps_the_schedule(seeded: None, client: TestClient) -> None:
    """The register's own category edit and a split correct the row too."""
    _, row = _paid(client, "posted")
    before = _listed(client, row)
    resp = client.patch(f"/transactions/{row}", json={"category": BONUS})
    assert resp.status_code == 200, resp.text
    assert _listed(client, row)["schedule"] == before["schedule"]
    resp = client.put(
        f"/transactions/{row}/split",
        json={
            "lines": [
                {"category": SALARY, "amount": "2600.00"},
                {"category": TAXES, "amount": "-100.00"},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    assert _listed(client, row)["schedule"] == before["schedule"] is not None


def test_an_edited_occurrence_pays_no_other_occurrence(seeded: None, client: TestClient) -> None:
    """Correcting a posted occurrence never makes it a manual transaction
    another schedule's bill could be matched with."""
    from purser import hand_entries
    from purser.models import Transaction
    from tests.test_schedule_lines import _session

    schedule, row = _paid(client, "posted")
    _edit(client, row, amount="2501.00")
    with _session() as session:
        head = session.get_one(Transaction, uuid.UUID(_head(row)))
        assert str(head.schedule_id) == schedule["id"]
        assert head.occurrence_date == today()
        assert not hand_entries.entered_by_hand(head)


def test_the_schedule_shows_the_edited_amount_of_what_paid_it(
    seeded: None, client: TestClient
) -> None:
    schedule, row = _paid(client, "matched")

    def paid() -> dict[str, Any]:
        (instance,) = client.get(f"/schedules/{schedule['id']}").json()["matched_instances"]
        actual: dict[str, Any] = instance["certainty"]["actual"]
        return actual

    assert (paid()["transaction_id"], Decimal(paid()["amount"])) == (row, Decimal("2500.00"))
    _edit(client, row, amount="2501.00")
    assert (paid()["transaction_id"], Decimal(paid()["amount"])) == (row, Decimal("2501.00"))
    assert paid()["status"] == "posted"
    assert Decimal(paid()["variance"]["amount"]) == Decimal("1.00")


# ---------------------------------------------------------------------------
# The occurrence's evidence, after an edit
# ---------------------------------------------------------------------------


def _certainties(client: TestClient, schedule_id: str, row: str) -> list[dict[str, Any]]:
    """The occurrence's certainty, by its slot and by its transaction."""
    out = []
    for url in (
        f"/schedules/{schedule_id}/occurrences/{today().isoformat()}/certainty",
        f"/schedules/instances/{row}/certainty",
    ):
        resp = client.get(url)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        out.append({k: body[k] for k in ("original", "amount", "date", "history")})
    return out


def _confirm_amount(client: TestClient, occurrence: str, note: str) -> None:
    resp = client.patch(
        f"/schedules/instances/{occurrence}/certainty",
        json={
            "amount": {
                "state": "confirmed",
                "source": "invoice",
                "as_of": today().isoformat(),
                "note": note,
            }
        },
    )
    assert resp.status_code == 200, resp.text


def test_an_edited_occurrence_keeps_its_evidence(seeded: None, client: TestClient) -> None:
    schedule = _paycheck(client, lines=None, amount="2500.00", amount_type="estimated")
    row = _occurrence(client, schedule["id"])
    _confirm_amount(client, row, "Synthetic invoice")
    assert client.post(f"/transactions/{row}/post").status_code == 200
    before = _certainties(client, schedule["id"], row)
    assert before[0]["original"]["amount"] == "2500.0000"
    assert (before[0]["amount"]["state"], before[0]["amount"]["source"]) == ("confirmed", "invoice")

    _edit(client, row, payee="First Edit")
    assert _certainties(client, schedule["id"], row) == before
    second = _edit(client, row, amount="2501.00")
    after = _certainties(client, schedule["id"], row)
    # Another amount is no longer what the invoice said.
    for shown in after:
        assert shown["original"] == before[0]["original"]
        assert shown["amount"]["state"] == "estimated"
        assert Decimal(shown["amount"]["evidence_value"]) == Decimal("2500.00")
    assert client.post(f"/transactions/edits/{second['edit_id']}/undo").status_code == 200
    assert _certainties(client, schedule["id"], row) == before


def test_an_edited_occurrence_reads_its_newest_evidence(seeded: None, client: TestClient) -> None:
    """An undone match reopens the occurrence as a row with its own evidence:
    an edit reads that, not the evidence from before the match."""
    schedule = _paycheck(client, lines=None, amount="2500.00", amount_type="estimated")
    row = _occurrence(client, schedule["id"])
    _confirm_amount(client, row, "Before the match")
    match = _match(client, row, _feed())
    assert client.post(f"/matching/{match}/unmatch").status_code == 200
    _confirm_amount(client, row, "After the match")
    assert client.post(f"/transactions/{row}/post").status_code == 200
    _edit(client, row, payee="Renamed Payer")
    for shown in _certainties(client, schedule["id"], row):
        assert shown["amount"]["note"] == "After the match"


# ---------------------------------------------------------------------------
# An entered occurrence taken out and brought back
# ---------------------------------------------------------------------------


def _enter(client: TestClient, **fields: Any) -> tuple[dict[str, Any], str]:
    schedule = _paycheck(client, payee="ACME", **fields)
    row = _occurrence(client, schedule["id"])
    resp = client.post(f"/expected/{row}/enter")
    assert resp.status_code == 200, resp.text
    return schedule, row


def _back_as_it_was(client: TestClient, row: str, how: str) -> None:
    if how == "void":
        assert client.post(f"/transactions/{row}/void").status_code == 200
        assert client.post(f"/transactions/{row}/restore").status_code == 200
    elif how == "unlink":
        other = _feed("-2500.00", account=SAVINGS, payee="MOVE")
        resp = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": other, "incoming_id": row}
        )
        assert resp.status_code == 200, resp.text
        transfer = resp.json()["merged_transaction_id"]
        assert client.post(f"/transactions/{transfer}/unlink-transfer").status_code == 200
    else:
        assert client.delete(f"/transactions/{row}/split").status_code == 200


@pytest.mark.parametrize("how", ["void", "unlink", "unsplit"])
def test_an_entered_occurrence_comes_back_as_itself(
    seeded: None, client: TestClient, how: str
) -> None:
    fields = {} if how == "unsplit" else {"lines": None, "amount": "2500.00"}
    schedule, row = _enter(client, **fields)
    before = _listed(client, row)
    assert before["status"] == "pending"
    evidence = _certainties(client, schedule["id"], row)
    open_before = _instances(client, schedule["id"])
    assert [i for i, _ in open_before].count(row) == 1

    _back_as_it_was(client, row, how)
    after = _listed(client, row)
    assert (after["schedule"], after["schedule_id"]) == (before["schedule"], schedule["id"])
    assert after["status"] == "pending"
    assert _certainties(client, schedule["id"], row) == evidence
    # Entered once, and the next occurrence is as it was, now and after a pass.
    assert _instances(client, schedule["id"]) == open_before
    assert client.post("/schedules/materialize").status_code == 200
    assert _instances(client, schedule["id"]) == open_before

    # Its bank row settles it, once, and nothing else.
    balance = _balances(client)[CHECKING]
    _feed(payee="ACME")
    assert client.post("/matching/run").json()["auto_matched"] == 1
    assert client.post("/matching/run").json()["auto_matched"] == 0
    assert _balances(client)[CHECKING] == balance
    assert _instances(client, schedule["id"]) == [i for i in open_before if i[0] != row]
    (paid,) = client.get(f"/schedules/{schedule['id']}").json()["matched_instances"]
    assert paid["occurrence_date"] == today().isoformat()


def test_undoing_the_match_of_a_restored_occurrence_keeps_its_evidence(
    seeded: None, client: TestClient
) -> None:
    schedule = _paycheck(client, payee="ACME", lines=None, amount="2500.00")
    row = _occurrence(client, schedule["id"])
    _confirm_amount(client, row, "Synthetic invoice")
    assert client.post(f"/expected/{row}/enter").status_code == 200
    _back_as_it_was(client, row, "void")
    match = _match(client, row, _feed(payee="ACME"))
    assert client.post(f"/matching/{match}/unmatch").status_code == 200
    for shown in _certainties(client, schedule["id"], row):
        assert (shown["amount"]["state"], shown["amount"]["note"]) == (
            "confirmed",
            "Synthetic invoice",
        )


@pytest.mark.parametrize("status", ["pending", "posted"])
def test_an_occurrence_behind_a_split_line_comes_back_as_itself(
    clean_db: None, db_session: Session, status: str
) -> None:
    """Removing a split gives back the rows its lines were backed by."""
    from purser import ledger, splits
    from purser.core import ledger as core
    from purser.models import Schedule, Transaction
    from tests.test_merges_starting_figure import _token
    from tests.test_migration_merges import Ledger

    book = Ledger(db_session)
    schedule = Schedule(
        name="Plan deposit",
        account_id=book.plan.id,
        category_path=str(book.misc.path),
        rrule="FREQ=MONTHLY",
        dtstart=today(),
        amount_type="fixed",
        amount=Decimal("100.00"),
        source="manual",
    )
    db_session.add(schedule)
    db_session.flush()
    backer = ledger.create_flat_transaction(
        db_session,
        account_ref=str(book.plan.id),
        category_ref=str(book.misc.id),
        amount=Decimal("100.00"),
        date=today(),
        requested_status=core.Status(status),
        origin=core.Origin.RULE,
        token=None,
        schedule_id=schedule.id,
        occurrence_date=today(),
    )
    head = book.backed_split("700.00", 20, [(book.plan, "-100.00", [backer])])
    out = splits.unsplit_transaction(db_session, tx_id=head.id, token=_token(db_session))
    (restored,) = out["restored_ids"]
    clone = db_session.get_one(Transaction, uuid.UUID(restored))
    assert (clone.status, clone.schedule_id, clone.occurrence_date) == (
        status,
        schedule.id,
        backer.date,
    )
