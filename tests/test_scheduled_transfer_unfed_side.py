"""A scheduled transfer to an account with no bank feed keeps both sides when
the fed account's one-sided bank row settles it (issue #1299).

The bank row becomes the transfer: its category leg moves to the account with
no feed, at the bank's amount, so both balances get the money. Accept, a
person's match, automatic settlement and the carry to a pending's posted
successor share that write (``replacement.take``); undoing the match gives the
bank row its earlier category back and opens the occurrence again in its slot.
With a feed on both accounts nothing changes: the matched row waits for its
counterpart (decision 65).

Synthetic data only; dates come from the pinned clock.
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import lineage, matching
from purser.db import get_sessionmaker
from purser.feed import reconcile
from purser.models import Account, AuditLog, Match, Transaction
from tests.conftest import today
from tests.test_auto_match import _recommend
from tests.test_entry_counts_until_cleared import _transfer_receipt
from tests.test_hand_entry_settlement import _connect
from tests.test_transfer_pair_suggestions import (
    CHECKING,
    SAVINGS,
    seeded,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("seeded")

UTILITIES = "expenses.utilities"


def _schedule(client: TestClient) -> tuple[str, str]:
    """A monthly transfer of 100.00 from checking to the reserve account,
    not entered automatically; (schedule id, today's occurrence id)."""
    response = client.post(
        "/schedules",
        json={
            "name": "Example card payment",
            "account": CHECKING,
            "counterparty_account": SAVINGS,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount": "-100.00",
            "amount_type": "fixed",
            "amount_match": "exact",
            "autopost_policy": "wait_for_match",
        },
    )
    assert response.status_code == 201, response.text
    schedule_id = str(response.json()["id"])
    return schedule_id, _slot(client, schedule_id)


def _slot(client: TestClient, schedule_id: str) -> str:
    details = client.get(f"/schedules/{schedule_id}").json()
    return str(
        next(row["transaction_id"] for row in details["instances"] if row["date"] == str(today()))
    )


def _next_due(client: TestClient, schedule_id: str) -> str:
    return str(client.get(f"/schedules/{schedule_id}").json()["next_due"])


def _balance(client: TestClient, path: str) -> Decimal:
    account = next(
        a
        for a in client.get("/accounts", params={"include_hidden": True}).json()
        if a["path"] == path
    )
    resp = client.get(f"/accounts/{account['id']}/balance")
    assert resp.status_code == 200, resp.text
    return Decimal(resp.json()["balance"])


def _balances(client: TestClient) -> tuple[Decimal, Decimal]:
    return _balance(client, CHECKING), _balance(client, SAVINGS)


def _run() -> dict[str, int]:
    with get_sessionmaker().begin() as session:
        return matching.run_matching(session)


def _head(tx_id: str) -> dict[str, Any]:
    """The live row carrying ``tx_id``'s bank line: its status and the paths
    of its legs."""
    with get_sessionmaker()() as session:
        head_id = lineage.current_rows(session, [uuid.UUID(tx_id)])[uuid.UUID(tx_id)]
        row = session.get_one(Transaction, head_id)
        return {
            "id": str(row.id),
            "status": row.status,
            "paths": sorted(str(p.account.path) for p in row.postings),
        }


def _row(tx_id: str) -> tuple[str, str | None]:
    with get_sessionmaker()() as session:
        row = session.get_one(Transaction, uuid.UUID(tx_id))
        return row.status, None if row.superseded_by is None else str(row.superseded_by)


def _match(state: str) -> Match:
    with get_sessionmaker()() as session:
        return session.scalars(select(Match).where(Match.state == state)).one()


def _uncategorized(paths: list[str]) -> bool:
    return CHECKING in paths and any(p.startswith("expenses.uncategorized") for p in paths)


def _settled(client: TestClient, bank: str, occurrence: str) -> None:
    """Both accounts carry the transfer once, through the bank row."""
    head = _head(bank)
    assert head["paths"] == sorted([CHECKING, SAVINGS])
    assert _row(occurrence) == ("void", head["id"] if head["id"] == bank else bank)
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))


def _undo(client: TestClient, schedule_id: str, bank: str) -> None:
    """Undo the settlement: the occurrence is open again in its slot, the
    bank row is one-sided with its earlier category, savings loses the money."""
    assert _next_due(client, schedule_id) > str(today())  # the settled slot is filled
    resp = client.post(f"/matching/{_match('confirmed').id}/unmatch")
    assert resp.status_code == 200, resp.text
    reopened = _slot(client, schedule_id)
    detail = client.get(f"/transactions/{reopened}").json()
    assert detail["status"] == "expected"
    assert _next_due(client, schedule_id) == str(today())
    assert _uncategorized(_head(bank)["paths"]), _head(bank)
    assert _balances(client) == (Decimal("-100.00"), Decimal("0"))


def test_accepting_the_proposal_keeps_the_unfed_side_and_undo_restores_it(
    admin_client: TestClient,
) -> None:
    client = admin_client
    _connect(CHECKING)
    _recommend(client)
    schedule_id, occurrence = _schedule(client)
    bank = _transfer_receipt(CHECKING, "-100.00")
    assert _run()["proposed"] == 1
    assert _next_due(client, schedule_id) == str(today())
    resp = client.post(f"/matching/{_match('proposed').id}/confirm")
    assert resp.status_code == 200, resp.text
    _settled(client, bank, occurrence)
    _undo(client, schedule_id, bank)


def test_a_persons_match_keeps_the_unfed_side(admin_client: TestClient) -> None:
    client = admin_client
    _connect(CHECKING)
    _schedule_id, occurrence = _schedule(client)
    bank = _transfer_receipt(CHECKING, "-100.00")
    resp = client.post("/matching/match", json={"expected_id": occurrence, "posted_id": bank})
    assert resp.status_code == 200, resp.text
    _settled(client, bank, occurrence)


def test_automatic_settlement_keeps_the_unfed_side_and_undo_restores_it(
    admin_client: TestClient,
) -> None:
    client = admin_client
    _connect(CHECKING)
    schedule_id, occurrence = _schedule(client)
    bank = _transfer_receipt(CHECKING, "-100.00", description="Transfer to Reserve")
    result = _run()
    assert result["rule_confirmed"] + result["auto_matched"] == 1, result
    _settled(client, bank, occurrence)
    with get_sessionmaker()() as session:
        converted = session.scalars(
            select(AuditLog).where(
                AuditLog.action == "transaction.categorize",
                AuditLog.entity_id == uuid.UUID(bank),
            )
        ).one()
    after = converted.before_after["after"]
    assert after["source"] == "schedule" and after["category"] == f"[{SAVINGS}]"
    _undo(client, schedule_id, bank)


def test_a_persons_category_is_not_overridden_automatically(admin_client: TestClient) -> None:
    client = admin_client
    _connect(CHECKING)
    _schedule(client)
    bank = _transfer_receipt(CHECKING, "-100.00")
    resp = client.patch(f"/transactions/{bank}", json={"category": UTILITIES})
    assert resp.status_code == 200, resp.text
    head = _head(bank)["id"]
    result = _run()
    assert result["proposed"] == 1 and result["auto_matched"] + result["rule_confirmed"] == 0
    assert _head(bank)["paths"] == sorted([CHECKING, UTILITIES])
    # Accepting it is the person saying this row is the transfer.
    resp = client.post(f"/matching/{_match('proposed').id}/confirm")
    assert resp.status_code == 200, resp.text
    assert _head(head)["paths"] == sorted([CHECKING, SAVINGS])
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    resp = client.post(f"/matching/{_match('confirmed').id}/unmatch")
    assert resp.status_code == 200, resp.text
    assert _head(head)["paths"] == sorted([CHECKING, UTILITIES])
    assert _balances(client) == (Decimal("-100.00"), Decimal("0"))
    with get_sessionmaker()() as session:
        restored = session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "transaction.categorize")
            .order_by(AuditLog.seq.desc())
            .limit(1)
        ).one()
    assert restored.before_after["after"]["source"] == "person"
    assert restored.before_after["after"]["restored"] is True


def test_with_a_feed_on_both_accounts_the_row_waits_for_its_counterpart(
    admin_client: TestClient,
) -> None:
    """Decision 65, unchanged: the matched row stays one-sided, held for the
    other account's bank row."""
    client = admin_client
    _connect(CHECKING, SAVINGS)
    _recommend(client)
    _schedule(client)
    bank = _transfer_receipt(CHECKING, "-100.00")
    assert _run()["proposed"] == 1
    resp = client.post(f"/matching/{_match('proposed').id}/confirm")
    assert resp.status_code == 200, resp.text
    assert _uncategorized(_head(bank)["paths"]), _head(bank)
    assert _balances(client) == (Decimal("-100.00"), Decimal("0"))
    with get_sessionmaker()() as session:
        held = matching.scheduled_transfer_holds(session)
        assert uuid.UUID(bank) in held
        assert (
            held[uuid.UUID(bank)].pair_account_id
            == session.scalars(select(Account.id).where(Account.path == SAVINGS)).one()
        )


def _post(pending: str, *, payee: str | None = None) -> str:
    """The bank posts the pending as a new row (decision 69); the posted row's id."""
    posted = _transfer_receipt(CHECKING, "-100.00", payee=payee)
    with get_sessionmaker()() as session:
        account_id = session.scalars(select(Account.id).where(Account.path == CHECKING)).one()
        reconcile.void_pending(
            session,
            session.get_one(Transaction, uuid.UUID(pending)),
            successor=session.get_one(Transaction, uuid.UUID(posted)),
            account_id=account_id,
        )
        session.commit()
    return posted


def _live_transfers() -> int:
    """Live chain heads with legs on both checking and savings."""
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(Transaction).where(
                Transaction.status.in_(["pending", "posted"]),
                Transaction.superseded_by.is_(None),
                lineage.chain_head_clause(),
            )
        ).all()
        return sum(
            {str(p.account.path) for p in row.postings} == {CHECKING, SAVINGS} for row in rows
        )


def test_a_converted_pending_that_posts_carries_the_transfer_once(
    admin_client: TestClient,
) -> None:
    client = admin_client
    _connect(CHECKING)
    schedule_id, occurrence = _schedule(client)
    pending = _transfer_receipt(
        CHECKING, "-100.00", status="pending", description="Transfer to Reserve"
    )
    result = _run()
    assert result["rule_confirmed"] + result["auto_matched"] == 1, result
    _settled(client, pending, occurrence)
    posted = _post(pending)
    assert _live_transfers() == 1
    assert _head(posted)["paths"] == sorted([CHECKING, SAVINGS])
    assert _match("confirmed").posted_id == uuid.UUID(posted)
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    _undo(client, schedule_id, posted)
    assert _live_transfers() == 0


def test_a_persons_own_conversion_and_the_match_carry_convert_the_posted_row_once(
    admin_client: TestClient,
) -> None:
    """A person made the pending a transfer to the reserve account by hand
    and the occurrence settled against it: when it posts, the feed carries the
    person's conversion to the posted row and the match follows it there
    without converting it again."""
    client = admin_client
    _connect(CHECKING)
    _schedule_id, occurrence = _schedule(client)
    pending = _transfer_receipt(CHECKING, "-100.00", status="pending")
    resp = client.patch(f"/transactions/{pending}", json={"category": f"[{SAVINGS}]"})
    assert resp.status_code == 200, resp.text
    resp = client.post("/matching/match", json={"expected_id": occurrence, "posted_id": pending})
    assert resp.status_code == 200, resp.text
    assert _row(occurrence) == ("void", pending)
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    posted = _post(pending)
    assert _live_transfers() == 1
    assert _head(posted)["paths"] == sorted([CHECKING, SAVINGS])
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))


def _deposit(amount: str) -> str:
    """A bank-looking row on the reserve account (no feed): a file import's."""
    from purser import ledger
    from purser.core.ledger import Origin, Status
    from purser.feed.importer import _uncategorized

    with get_sessionmaker()() as session:
        row = ledger.create_flat_transaction(
            session,
            account_ref=SAVINGS,
            category_ref=str(_uncategorized(session, income=Decimal(amount) > 0).id),
            amount=Decimal(amount),
            date=today(),
            description="Example deposit",
            requested_status=Status.POSTED,
            origin=Origin.IMPORT,
            content_hash=uuid.uuid4().hex,
            token=None,
        )
        session.commit()
        return str(row.id)


def _accepted(client: TestClient, status: str) -> str:
    """Accept the occurrence's proposal on a checking bank row; the row's id."""
    _connect(CHECKING)
    _recommend(client)
    _schedule(client)
    bank = _transfer_receipt(CHECKING, "-100.00", status=status)
    assert _run()["proposed"] == 1
    resp = client.post(f"/matching/{_match('proposed').id}/confirm")
    assert resp.status_code == 200, resp.text
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    return bank


def _join_deposit(client: TestClient, bank: str) -> str:
    deposit = _deposit("100.00")
    resp = client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": _head(bank)["id"], "incoming_id": deposit},
    )
    assert resp.status_code == 200, resp.text
    assert _row(deposit)[0] == "void"
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    return deposit


@pytest.mark.parametrize("status", ["posted", "pending"])
def test_undo_is_refused_while_the_transfer_carries_a_joined_row(
    admin_client: TestClient, status: str
) -> None:
    client = admin_client
    bank = _accepted(client, status)
    _join_deposit(client, bank)
    head = _head(bank)
    match_id = _match("confirmed").id
    for route in ("unmatch", "review"):
        resp = client.post(f"/matching/{match_id}/{route}")
        assert resp.status_code == 422, resp.text
        assert "unlink this transfer first" in resp.json()["detail"]
    assert _match("confirmed").id == match_id
    assert _head(bank) == head
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    # Unlinked, the deposit is back on its own and Undo gives the row back.
    resp = client.post(f"/transactions/{head['id']}/unlink-transfer")
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/matching/{match_id}/unmatch")
    assert resp.status_code == 200, resp.text
    assert _uncategorized(_head(bank)["paths"]), _head(bank)
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))


def test_a_pending_accepted_and_undone_in_place(admin_client: TestClient) -> None:
    client = admin_client
    bank = _accepted(client, "pending")
    assert _head(bank)["id"] == bank  # converted in place
    resp = client.post(f"/matching/{_match('confirmed').id}/unmatch")
    assert resp.status_code == 200, resp.text
    assert _head(bank)["id"] == bank and _uncategorized(_head(bank)["paths"])
    assert _balances(client) == (Decimal("-100.00"), Decimal("0"))


@pytest.mark.parametrize("status", ["posted", "pending"])
def test_a_payee_a_person_chose_stays_when_the_transfer_is_undone(
    admin_client: TestClient, status: str
) -> None:
    """The row stops being a transfer; the payee chosen since the match is
    the person's and is no reason to keep the match's transfer (#1596)."""
    client = admin_client
    bank = _accepted(client, status)
    resp = client.patch(f"/transactions/{_head(bank)['id']}", json={"payee": "Rainy day"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/matching/{_match('confirmed').id}/unmatch")
    assert resp.status_code == 200, resp.text
    assert _uncategorized(_head(bank)["paths"]), _head(bank)
    detail = client.get(f"/transactions/{_head(bank)['id']}").json()
    assert detail["payee"] == "Rainy day"
    assert _balances(client) == (Decimal("-100.00"), Decimal("0"))


@pytest.mark.parametrize("payee", ["Example Utility Co", ""])
def test_a_persons_category_and_payee_on_the_pending_survive_its_posting(
    admin_client: TestClient, payee: str
) -> None:
    """Accept converts the pending, the bank posts it, Undo gives the posted
    row the category the person chose on the pending; their payee stays."""
    client = admin_client
    _connect(CHECKING)
    _recommend(client)
    _schedule(client)
    bank = "EXAMPLE BANK TEXT"
    pending = _transfer_receipt(CHECKING, "-100.00", status="pending", payee=bank)
    resp = client.patch(f"/transactions/{pending}", json={"category": UTILITIES, "payee": payee})
    assert resp.status_code == 200, resp.text
    assert _run()["proposed"] == 1
    resp = client.post(f"/matching/{_match('proposed').id}/confirm")
    assert resp.status_code == 200, resp.text
    posted = _post(pending, payee=bank)
    head = _head(posted)
    assert head["paths"] == sorted([CHECKING, SAVINGS])
    assert client.get(f"/transactions/{head['id']}").json()["payee"] == (payee or None)
    resp = client.post(f"/matching/{_match('confirmed').id}/unmatch")
    assert resp.status_code == 200, resp.text
    restored = _head(posted)
    assert restored["paths"] == sorted([CHECKING, UTILITIES])
    assert client.get(f"/transactions/{restored['id']}").json()["payee"] == (payee or None)
    assert _balances(client) == (Decimal("-100.00"), Decimal("0"))
    with get_sessionmaker()() as session:
        latest = session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "transaction.categorize")
            .order_by(AuditLog.seq.desc())
            .limit(1)
        ).one()
    assert latest.before_after["after"]["source"] == "person"


def test_a_converted_pending_with_a_joined_row_keeps_it_when_it_posts(
    admin_client: TestClient,
) -> None:
    client = admin_client
    pending = _accepted(client, "pending")
    deposit = _join_deposit(client, pending)
    posted = _post(pending)
    assert _live_transfers() == 1
    head = _head(posted)
    assert head["paths"] == sorted([CHECKING, SAVINGS])
    assert _row(deposit)[0] == "void"
    with get_sessionmaker()() as session:
        from purser import transfers

        assert transfers.has_linked_originals(session, uuid.UUID(head["id"]))
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
    resp = client.post(f"/matching/{_match('confirmed').id}/unmatch")
    assert resp.status_code == 422, resp.text


def test_a_joined_pending_that_posts_unlinks_and_undoes_to_its_earlier_category(
    admin_client: TestClient,
) -> None:
    """Accept the pending, join a deposit, the bank posts it (the feed's own
    conversion carries this match's record), unlink, then Undo."""
    client = admin_client
    pending = _accepted(client, "pending")
    _join_deposit(client, pending)
    posted = _post(pending)
    match_id = _match("confirmed").id
    resp = client.post(f"/matching/{match_id}/unmatch")
    assert resp.status_code == 422, resp.text
    resp = client.post(f"/transactions/{_head(posted)['id']}/unlink-transfer")
    assert resp.status_code == 200, resp.text
    assert _balances(client) == (Decimal("-100.00"), Decimal("200.00"))
    resp = client.post(f"/matching/{match_id}/unmatch")
    assert resp.status_code == 200, resp.text
    assert _uncategorized(_head(posted)["paths"]), _head(posted)
    assert _balances(client) == (Decimal("-100.00"), Decimal("100.00"))
