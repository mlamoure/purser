"""A pending transfer can settle against a bank transfer without moving receipts."""

from decimal import Decimal
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from purser import matching, suggestions
from purser.db import get_sessionmaker
from purser.models import Match, Transaction
from tests.conftest import today
from tests.revision_rows import exact_revision, live_revision_id
from tests.test_entry_counts_until_cleared import _transfer_receipt
from tests.test_hand_entry_settlement import _connect
from tests.test_historical_edits import apply, preview
from tests.test_matching import _imported
from tests.test_qif import TRANSFER_QIF
from tests.test_transfer_pair_suggestions import (
    CHECKING,
    SAVINGS,
    _pair,
    _pass,
    seeded,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("seeded")


def _group(
    client: TestClient, engine: Engine, *, status: str = "posted", automatic: bool = False
) -> tuple[str, str, str]:
    debit, credit = _pair(
        client,
        engine,
        "100.00",
        0,
        1,
        to=SAVINGS,
        out_status=status,
        in_status=status,
        out_text="Example savings transfer",
    )
    if automatic:
        assert _pass()["transfers_auto_linked"] == 1
        return debit, debit, credit
    response = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": debit, "incoming_id": credit}
    )
    assert response.status_code == 200, response.text
    return response.json()["merged_transaction_id"], debit, credit


def _manual(client: TestClient, amount: str = "100.00") -> str:
    response = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": SAVINGS,
            "amount": amount,
            "date": today().isoformat(),
            "status": "pending",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _occurrence(client: TestClient, *, enter: bool, fixed: bool = False) -> str:
    response = client.post(
        "/schedules",
        json={
            "name": "Example card payment",
            "account": CHECKING,
            "counterparty_account": SAVINGS,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount": "-100.00" if fixed else "-120.00",
            "amount_type": "fixed" if fixed else "estimated",
            "amount_match": "exact" if fixed else "any",
            "autopost_policy": "wait_for_match",
        },
    )
    assert response.status_code == 201, response.text
    details = client.get(f"/schedules/{response.json()['id']}").json()
    entry = next(
        row["transaction_id"] for row in details["instances"] if row["date"] == str(today())
    )
    if enter:
        response = client.post(f"/expected/{entry}/enter")
        assert response.status_code == 200, response.text
        assert exact_revision(entry)["status"] == "pending"
    return entry


def _run() -> dict[str, int]:
    with get_sessionmaker().begin() as session:
        return matching.run_matching(session)


def _opening(client: TestClient) -> tuple[Decimal, ...]:
    return tuple(
        Decimal(
            client.get("/forecast", params={"account": account, "days": 1}).json()["start_balance"]
        )
        for account in (CHECKING, SAVINGS)
    )


@pytest.mark.parametrize("enter", [True, False])
def test_scheduled_transfer_matches_existing_bank_transfer(
    client: TestClient, migrated_engine: Engine, enter: bool
) -> None:
    grouped, debit, credit = _group(client, migrated_engine, automatic=True)
    bank_revision = live_revision_id(grouped)
    entry = _occurrence(client, enter=enter)
    original = exact_revision(entry)
    result = _run()
    assert result["rule_confirmed"] + result["auto_matched"] == 1, result
    assert exact_revision(entry)["superseded_by"] == bank_revision
    assert exact_revision(debit)["superseded_by"] == bank_revision
    assert exact_revision(credit)["superseded_by"] == bank_revision
    assert _opening(client) == (Decimal("-100"), Decimal("100"))
    with get_sessionmaker()() as session:
        match = matching.live_match_on(session, matching._load_tx(session, UUID(bank_revision)))
        assert match is not None
        match_id = match.match.id
    undone = client.post(f"/matching/{match_id}/unmatch")
    assert undone.status_code == 200, undone.text
    restored = exact_revision(live_revision_id(entry, role="occurrence"))
    assert (restored["status"], restored["amount"]) == (original["status"], original["amount"])
    assert live_revision_id(grouped) == bank_revision


def test_find_and_undo_pending_manual_transfer(client: TestClient, migrated_engine: Engine) -> None:
    grouped, debit, credit = _group(client, migrated_engine)
    entry = _manual(client)
    detail = client.get(f"/expected/{entry}").json()
    assert detail["can_match"]
    assert detail["open"]
    _imported(client, migrated_engine, SAVINGS, "100.00", today(), payee="Standalone credit")
    response = client.get(f"/expected/{entry}/candidates")
    assert response.status_code == 200, response.text
    assert {row["transaction_id"] for row in response.json()["rows"]} == {grouped}
    linked = client.post(f"/expected/{entry}/link", json={"posted_id": grouped})
    assert linked.status_code == 200, linked.text
    other = _manual(client)
    refused = client.post("/matching/match", json={"expected_id": other, "posted_id": grouped})
    assert refused.status_code == 422, refused.text
    undone = client.post(f"/matching/{linked.json()['match_id']}/unmatch")
    assert undone.status_code == 200, undone.text
    restored = live_revision_id(entry, role="occurrence")
    assert exact_revision(restored)["status"] == "pending"
    unlinked = client.post(f"/transactions/{grouped}/unlink-transfer")
    assert unlinked.status_code == 200, unlinked.text
    assert len(unlinked.json()["resurrected_ids"]) == 2
    assert exact_revision(restored)["status"] == "pending"
    assert exact_revision(debit)["superseded_by"] == live_revision_id(debit)
    assert exact_revision(credit)["superseded_by"] == live_revision_id(credit)


def test_recommend_lists_pending_transfer_and_projects_the_bank_amount(
    client: TestClient, migrated_engine: Engine
) -> None:
    grouped, _, _ = _group(client, migrated_engine)
    entry = _manual(client)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    assert _opening(client) == (Decimal("-200"), Decimal("200"))
    assert _run()["proposed"] == 1
    assert _opening(client) == (Decimal("-100"), Decimal("100"))
    response = client.get("/suggestions", params={"kind": "match", "status": "open"})
    assert response.status_code == 200, response.text
    (card,) = response.json()
    (unmatched,) = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    assert unmatched["transaction_id"] == entry
    assert unmatched["proposed_posted_id"] == grouped
    accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    assert _opening(client) == (Decimal("-100"), Decimal("100"))
    assert exact_revision(entry)["superseded_by"] == live_revision_id(grouped)


def test_pending_group_is_matchable_and_a_flat_successor_reopens_the_entry(
    client: TestClient, migrated_engine: Engine
) -> None:
    grouped, _, _ = _group(client, migrated_engine, status="pending")
    entry = _manual(client)
    assert _run()["auto_matched"] == 1
    pending = live_revision_id(grouped)
    successor = _imported(
        client, migrated_engine, CHECKING, "-100.00", today(), payee="Bank posting"
    )
    with get_sessionmaker().begin() as session:
        bank = matching._load_tx(session, UUID(pending))
        posted = matching._load_tx(session, UUID(successor))
        live = matching.live_match_on(session, bank)
        assert live is not None
        bank.status = "void"
        bank.superseded_by = posted.id
        session.flush()
        assert matching.settle_voided_pending(session, live, successor=posted) == "released"
    assert exact_revision(live_revision_id(entry, role="occurrence"))["status"] == "pending"


def test_backed_manual_transfer_cannot_match_again(
    client: TestClient, migrated_engine: Engine
) -> None:
    _connect(CHECKING)
    entry = _manual(client)
    _imported(client, migrated_engine, CHECKING, "-100.00", today(), payee="Withdrawal")
    assert _pass()["transfers_absorbed"] == 1
    assert exact_revision(live_revision_id(entry))["status"] == "posted"
    grouped, _, _ = _group(client, migrated_engine)
    response = client.post("/matching/match", json={"expected_id": entry, "posted_id": grouped})
    assert response.status_code == 422, response.text


def test_unlink_after_label_correction_releases_the_match(
    client: TestClient, migrated_engine: Engine
) -> None:
    grouped, _, _ = _group(client, migrated_engine)
    entry = _manual(client)
    assert _run()["auto_matched"] == 1
    edit = {"payee": "Corrected bank payee"}
    corrected = apply(client, grouped, edit, preview(client, grouped, edit))
    assert corrected.status_code == 200, corrected.text
    response = client.post(f"/transactions/{grouped}/unlink-transfer")
    assert response.status_code == 200, response.text
    assert len(response.json()["resurrected_ids"]) == 2
    assert exact_revision(live_revision_id(entry, role="occurrence"))["status"] == "pending"


def test_bank_conversion_is_a_candidate(client: TestClient, migrated_engine: Engine) -> None:
    bank = _imported(client, migrated_engine, CHECKING, "-100.00", today(), payee="Bank withdrawal")
    converted = client.patch(f"/transactions/{bank}", json={"category": f"[{SAVINGS}]"})
    assert converted.status_code == 200, converted.text
    group = live_revision_id(bank)
    entry = _manual(client)
    assert _run()["auto_matched"] == 1
    assert exact_revision(entry)["superseded_by"] == group
    assert live_revision_id(bank) == group


@pytest.mark.parametrize("accounts", [(CHECKING, SAVINGS), (SAVINGS, CHECKING)])
def test_matcher_leaves_standalone_receipts_for_the_waiting_side_join(
    client: TestClient, accounts: tuple[str, str]
) -> None:
    _connect(*accounts)
    entry = _occurrence(client, enter=True, fixed=True)
    for account in accounts:
        amount = "-100.00" if account == CHECKING else "100.00"
        other = "Reserve" if account == CHECKING else "Everyday"
        receipt = _transfer_receipt(account, amount, description=f"Transfer {other}")
        stats = _run()
        assert stats["proposed"] + stats["rule_confirmed"] + stats["auto_matched"] == 0, stats
        assert _pass()["transfers_absorbed"] == 1
        assert exact_revision(receipt)["superseded_by"] == entry
        assert _opening(client) == (Decimal("-100"), Decimal("100"))


def test_a_changed_entered_amount_cannot_confirm_a_stale_exact_score(
    client: TestClient, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    grouped, _, _ = _group(client, migrated_engine)
    entry = _occurrence(client, enter=True, fixed=True)
    select_pair = matching._best_for_expected
    edited = False

    def edit_after_selection(
        session: Session,
        expected: Transaction,
        claimed: set[UUID],
        *,
        proposed_row: Transaction | None = None,
        holds_match: bool = False,
    ) -> matching.core_matching.Scored | None:
        nonlocal edited
        best = select_pair(
            session, expected, claimed, proposed_row=proposed_row, holds_match=holds_match
        )
        if expected.id == UUID(entry) and best is not None and not edited:
            edited = True
            response = client.patch(
                f"/transactions/{entry}", json={"amount": "-125.00", "account": CHECKING}
            )
            assert response.status_code == 200, response.text
        return best

    monkeypatch.setattr(matching, "_best_for_expected", edit_after_selection)
    result = _run()
    assert edited
    assert result["auto_matched"] + result["rule_confirmed"] == 0
    assert exact_revision(entry)["status"] == "pending"
    explicit = client.post("/matching/match", json={"expected_id": entry, "posted_id": grouped})
    assert explicit.status_code == 200, explicit.text
    assert abs(Decimal(explicit.json()["variance"])) == Decimal("25.00")


@pytest.mark.parametrize("planned", [False, True])
def test_group_cannot_settle_when_a_receipt_already_settles_another_entry(
    client: TestClient, migrated_engine: Engine, planned: bool
) -> None:
    debit = _imported(client, migrated_engine, CHECKING, "-100.00", today(), payee="Example debit")
    credit = _imported(client, migrated_engine, SAVINGS, "100.00", today(), payee="Example credit")
    created = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "amount": "-100.00",
            "date": str(today()),
            "status": "expected",
            "category": "expenses.utilities",
        },
    )
    assert created.status_code == 201, created.text
    settled = client.post(
        "/matching/match", json={"expected_id": created.json()["id"], "posted_id": debit}
    )
    assert settled.status_code == 200, settled.text
    linked = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": debit, "incoming_id": credit}
    )
    assert linked.status_code == 200, linked.text
    group = linked.json()["merged_transaction_id"]
    group_revision = UUID(live_revision_id(group))
    with get_sessionmaker()() as session:
        initial = matching.get_match(session, UUID(settled.json()["id"]))
        assert initial.state == "confirmed" and initial.posted_id != group_revision
    entry = _occurrence(client, enter=False, fixed=True) if planned else _manual(client)
    stats = _run()
    assert stats["auto_matched"] + stats["rule_confirmed"] + stats["proposed"] == 0, stats
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    assert _run()["proposed"] == 0
    assert client.get(f"/expected/{entry}/candidates").json()["rows"] == []
    attempt = client.post(f"/expected/{entry}/link", json={"posted_id": group})
    assert attempt.status_code == 422, attempt.text
    if planned:
        # An earlier matcher could already have offered this same group.
        entry_revision = UUID(live_revision_id(entry, role="occurrence"))
        with get_sessionmaker().begin() as session:
            proposal = Match(
                expected_id=entry_revision, posted_id=group_revision, score=0.95, state="proposed"
            )
            session.add(proposal)
            session.flush()
            proposal_id = proposal.id
        assert client.get("/matching/proposed").json() == []
        accept = client.post(f"/matching/{proposal_id}/confirm")
        assert accept.status_code == 422, accept.text
        with get_sessionmaker()() as session:
            assert not suggestions._live_match_fingerprints(session)
            assert (
                matching.proposed_settlements(
                    session, account_id=None, expected_ids=[entry_revision]
                )
                == {}
            )
        _run()
        with get_sessionmaker()() as session:
            assert matching.get_match(session, proposal_id).state == "rejected"


@pytest.mark.parametrize("waiting_side", [False, True])
def test_transfer_proposal_releases_its_bank_group_when_receiver_leaves_matching(
    client: TestClient, migrated_engine: Engine, waiting_side: bool
) -> None:
    if waiting_side:
        _connect(CHECKING, SAVINGS)
    group, _, _ = _group(client, migrated_engine)
    entry = _occurrence(client, enter=True, fixed=True) if waiting_side else _manual(client)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    assert _run()["proposed"] == 1
    if waiting_side:
        receipt = _transfer_receipt(CHECKING, "-100.00", description="Transfer to Reserve")
        assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
        assert _pass()["transfers_absorbed"] == 1
        assert exact_revision(receipt)["superseded_by"] == entry
        assert exact_revision(entry)["status"] == "posted"
    else:
        voided = client.post(f"/transactions/{entry}/void")
        assert voided.status_code == 200, voided.text
    assert client.get("/matching/proposed").json() == []
    other = _manual(client)
    candidates = client.get(f"/expected/{other}/candidates")
    assert {row["transaction_id"] for row in candidates.json()["rows"]} == {group}
    assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
    assert _run()["auto_matched"] == 1


def test_manual_rejection_follows_a_group_description_correction(
    client: TestClient, migrated_engine: Engine
) -> None:
    group, _, _ = _group(client, migrated_engine)
    entry = _manual(client)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    assert _run()["proposed"] == 1
    (match,) = client.get("/matching/proposed").json()
    rejected = client.post(f"/matching/{match['id']}/reject")
    assert rejected.status_code == 200, rejected.text
    edit = {"payee": "Corrected example payee"}
    corrected = apply(client, group, edit, preview(client, group, edit))
    assert corrected.status_code == 200, corrected.text
    assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
    assert _run()["auto_matched"] == 0
    assert exact_revision(entry)["status"] == "pending"


def test_recommend_checks_a_pending_manual_amount_changed_after_scoring(
    client: TestClient, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _group(client, migrated_engine)
    entry = _manual(client)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    select_pair = matching._best_for_entry
    edited = False

    def edit_after_selection(
        session: Session,
        expected: Transaction,
        claimed: set[UUID],
        *,
        proposed_row: Transaction | None = None,
    ) -> matching.core_matching.Scored | None:
        nonlocal edited
        best = select_pair(session, expected, claimed, proposed_row=proposed_row)
        if expected.id == UUID(entry) and best is not None and not edited:
            edited = True
            response = client.patch(
                f"/transactions/{entry}", json={"amount": "-125.00", "account": CHECKING}
            )
            assert response.status_code == 200, response.text
        return best

    monkeypatch.setattr(matching, "_best_for_entry", edit_after_selection)
    assert _run()["proposed"] == 0
    assert edited
    assert _opening(client) == (Decimal("-225"), Decimal("225"))


def test_changed_manual_amount_withdraws_an_existing_recommendation(
    client: TestClient, migrated_engine: Engine
) -> None:
    group, _, _ = _group(client, migrated_engine)
    entry = _manual(client)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    assert _run()["proposed"] == 1
    (card,) = client.get("/suggestions", params={"kind": "match", "status": "open"}).json()
    edited = client.patch(f"/transactions/{entry}", json={"amount": "-125.00", "account": CHECKING})
    assert edited.status_code == 200, edited.text
    assert client.get("/matching/proposed").json() == []
    assert client.get("/suggestions", params={"kind": "match", "status": "open"}).json() == []
    rejected = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
    assert rejected.status_code >= 400, rejected.text
    assert _opening(client) == (Decimal("-225"), Decimal("225"))
    assert _run()["proposed"] == 0
    other = _manual(client)
    candidates = client.get(f"/expected/{other}/candidates")
    assert {row["transaction_id"] for row in candidates.json()["rows"]} == {group}


def test_imported_whole_qif_transfer_is_not_a_converted_bank_receipt(client: TestClient) -> None:
    content = TRANSFER_QIF.replace("6/15/2024", today().strftime("%m/%d/%Y")).replace(
        "500.00", "100.00"
    )
    imported = client.post(
        "/import/qif",
        json={"content": content, "account_map": {"Checking": CHECKING, "Savings": SAVINGS}},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["transfers_created"] == 1
    entry = _manual(client)
    assert _run()["auto_matched"] == 0
    assert client.get(f"/expected/{entry}/candidates").json()["rows"] == []
