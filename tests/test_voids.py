"""Void a posted bank row as a correction to zero, with restore (issue #637
phase 1, DESIGN §4, decision 174).

The feed tests drive the REST surface over a mock bank: a duplicate the bank
delivered a second time is voided, every balance counts it once, no sync,
backfill or refetch brings it back, a purge with --include-corrections plus
a replay applies the void again, and restore undoes it exactly. The service
tests cover the guards with their remedies, the reasons, a voided pending's
restore and every pool the zero row stays out of. The property tests are in
``tests/test_void_properties.py``. All data is synthetic.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import categorize, crypto, db, ledger, matching, review, schedules, voids
from purser.admin import feed_repair
from purser.admin.feed_repair import RepairRefused
from purser.core import ledger as core
from purser.feed import importer
from purser.ledger import LedgerError, RowChanged
from purser.models import (
    Account,
    AccountStartingBalance,
    ApiToken,
    Connection,
    Match,
    Posting,
    RawFetch,
    Transaction,
    TransactionVoid,
    User,
)
from tests import test_feed
from tests.conftest import now, today
from tests.test_feed import FeedHarness, _account_id_by_path, payload_of

harness = test_feed.harness
feed_env = test_feed.feed_env


def _row(days_ago: int, amount: str, description: str, *, pending: bool = False) -> dict:
    return {
        "id": f"{description}-{days_ago}",
        "posted": int((now() - timedelta(days=days_ago)).timestamp()),
        "amount": amount,
        "description": description,
        **({"pending": True} if pending else {}),
    }


def _items(client: TestClient, account_id: str, **params: Any) -> list[dict]:
    resp = client.get(
        "/transactions", params={"account": account_id, "status": ["pending", "posted"], **params}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


def _difference(client: TestClient, account_id: str) -> Decimal:
    snapshot = client.get(f"/accounts/{account_id}").json()["bank_snapshot"]
    return Decimal(snapshot["comparison"]["difference"])


def _balance(client: TestClient, account_id: str) -> Decimal:
    snapshot = client.get(f"/accounts/{account_id}").json()["bank_snapshot"]
    return Decimal(snapshot["comparison"]["pending_inclusive_balance"])


def _starting_amount(account_id: str) -> Decimal | None:
    with db.get_sessionmaker()() as session:
        row = session.get(AccountStartingBalance, uuid.UUID(account_id))
        return Decimal(row.amount) if row is not None else None


def _networth(client: TestClient) -> Decimal:
    resp = client.get("/networth")
    assert resp.status_code == 200, resp.text
    return Decimal(resp.json()["net_worth"])


def _map_with_starting_balance(harness: FeedHarness, cid: str) -> str:
    """Sync (the fetch is archived), then map the account with a starting
    balance from the bank (decision 123), as the setup guide does."""
    harness.sync(cid)
    resp = harness.client.post(
        f"/connections/{cid}/map",
        json={
            "external_id": "Demo Checking",
            "create": {"name": "Checking", "type": "checking", "path": "assets.checking"},
            "starting_balance": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert "starting_balance" in resp.json(), resp.json()
    return str(resp.json()["account_id"])


def _by_description(items: list[dict], text: str) -> dict:
    (row,) = [i for i in items if i["description"] == text]
    return row


class _Duplicate:
    """A checking account whose bank re-delivered one charge a day later
    with its store number added: the masked-reference and re-described-row
    guards (decisions 44 and 74) need the same date, so it lands twice. The
    bank's balance counts it once."""

    def __init__(self, harness: FeedHarness) -> None:
        self.harness = harness
        self.first = _row(6, "-12.99", "STREAMCO")
        self.again = _row(5, "-12.99", "STREAMCO 0423")
        self.salary = _row(9, "250.00", "PAYROLL")
        harness.use_payload(payload_of([self.salary, self.first], balance="1000.00"))
        self.cid = harness.connect()
        self.account = _map_with_starting_balance(harness, self.cid)
        # The second delivery: the same charge again; the balance still
        # counts it once.
        self.payload = payload_of([self.salary, self.first, self.again], balance="1000.00")
        harness.use_payload(self.payload)
        assert harness.sync(self.cid)["imported"] == 1
        items = _items(harness.client, self.account)
        self.first_id = _by_description(items, "STREAMCO")["id"]
        self.again_id = _by_description(items, "STREAMCO 0423")["id"]

    def void(self, **body: Any) -> dict:
        body = body or {"reason": "duplicate", "duplicate_of": self.first_id}
        resp = self.harness.client.post(f"/transactions/{self.again_id}/void", json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()


class TestVoidADuplicateFeedRow:
    def test_every_balance_counts_the_charge_once(self, harness: FeedHarness) -> None:
        dup = _Duplicate(harness)
        client = harness.client
        starting = _starting_amount(dup.account)
        assert starting is not None
        assert _difference(client, dup.account) == Decimal("12.99")
        before_balance = _balance(client, dup.account)
        before_networth = _networth(client)

        voided = dup.void()
        assert voided["voided_id"] != dup.again_id
        assert voided["amount"] == "0.0000"
        assert voided["void"]["reason"] == "duplicate"
        assert voided["void"]["duplicate_of"] == dup.first_id
        assert voided["void"]["amount"] == "-12.9900"
        assert voided["description"] == "STREAMCO 0423 (voided)"
        assert voided["reconciliation_affected"] is False

        # The balance, the drift check, net worth: one charge.
        assert _balance(client, dup.account) == before_balance + Decimal("12.99")
        assert _difference(client, dup.account) == 0
        assert _networth(client) == before_networth + Decimal("12.99")
        # The starting balance is reseated and unchanged: the duplicate came
        # after it was set, so the void moves the balance back by itself.
        assert _starting_amount(dup.account) == starting
        # The register: the zero row is hidden; the running balance after the
        # last row is the account's balance.
        items = _items(client, dup.account)
        assert dup.again_id not in {i["id"] for i in items}
        assert voided["voided_id"] not in {i["id"] for i in items}
        assert Decimal(items[0]["balance"]) == _balance(client, dup.account)
        shown = _items(client, dup.account, include_voided=True)
        (zero,) = [i for i in shown if i["id"] == voided["voided_id"]]
        assert zero["void"]["reason"] == "duplicate" and zero["amount"] == "0.0000"
        # The original and its reversal stay in the ledger, linked.
        everything = _items(client, dup.account, include_collapsed=True)
        reversal = next(i for i in everything if i["description"] == f"Reversal of {dup.again_id}")
        assert Decimal(reversal["amount"]) == Decimal("12.99")
        original = client.get(f"/transactions/{dup.again_id}").json()
        assert original["status"] == "posted" and original["content_hash"]
        assert original["void"]["void_id"] == voided["void_id"]
        zero_detail = client.get(f"/transactions/{voided['voided_id']}").json()
        assert zero_detail["reverses_id"] == reversal["id"]

    def test_no_sync_backfill_or_refetch_brings_it_back(self, harness: FeedHarness) -> None:
        dup = _Duplicate(harness)
        dup.void()
        client = harness.client
        count = len(_items(client, dup.account, include_collapsed=True))
        assert harness.sync(dup.cid)["imported"] == 0
        assert harness.backfill(dup.cid, windows=1)["imported"] == 0
        resp = client.post(
            f"/connections/{dup.cid}/refetch",
            json={"start": (today() - timedelta(days=10)).isoformat()},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["imported"] == 0
        assert len(_items(client, dup.account, include_collapsed=True)) == count
        assert _difference(client, dup.account) == 0

    def test_purge_keeps_the_void_and_replay_applies_it_again(self, harness: FeedHarness) -> None:
        dup = _Duplicate(harness)
        voided = dup.void()
        client = harness.client
        balance = _balance(client, dup.account)
        with db.get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, "assets.checking")
            plan = feed_repair.purge_preflight(session, account, None)
            assert plan["voids_kept"] == 1
            assert voided["voided_id"] in plan["person_corrected"] or plan["person_corrected"]
            # A void is a correction: refused without --include-corrections.
            with pytest.raises(RepairRefused, match="include-corrections"):
                feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            session.rollback()
        with db.get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, "assets.checking")
            summary = feed_repair.execute_purge(
                session, account, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        assert summary["voids_kept"] == 1
        with db.get_sessionmaker()() as session:
            record = session.execute(select(TransactionVoid)).scalar_one()
            assert record.original_id is None and record.head_id is None
            assert record.duplicate_of is None and record.content_hash
            _c, fetch_ids = feed_repair.replay_plan(session, dup.cid, None)
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals["voids_reapplied"] == 1
        assert _balance(client, dup.account) == balance
        assert _difference(client, dup.account) == 0
        items = _items(client, dup.account, include_voided=True)
        zero = next(i for i in items if i["void"] is not None)
        assert zero["description"] == "STREAMCO 0423 (voided)"
        # A second replay is a no-op; restore still works afterwards.
        with db.get_sessionmaker()() as session:
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals["imported"] == 0 and totals.get("voids_reapplied", 0) == 0
        resp = client.post(f"/transactions/{zero['id']}/restore")
        assert resp.status_code == 200, resp.text
        assert _balance(client, dup.account) == balance - Decimal("12.99")

    def test_restore_brings_the_row_back_once(self, harness: FeedHarness) -> None:
        dup = _Duplicate(harness)
        client = harness.client
        before = _balance(client, dup.account)
        voided = dup.void()
        resp = client.post(f"/transactions/{voided['voided_id']}/restore")
        assert resp.status_code == 200, resp.text
        restored = resp.json()
        assert restored["amount"] == "-12.9900"
        assert restored["description"] == "STREAMCO 0423"
        assert restored["category_path"] == voided["category_path"]
        assert restored["void"] is None
        assert _balance(client, dup.account) == before
        assert _difference(client, dup.account) == Decimal("12.99")
        # A second restore is refused, by either id.
        for ref in (voided["voided_id"], dup.again_id):
            again = client.post(f"/transactions/{ref}/restore")
            assert again.status_code == 422 and "already restored" in again.text
        # Voiding again writes a second record.
        resp = client.post(
            f"/transactions/{restored['id']}/void",
            json={"reason": "other", "note": "the bank confirmed one charge"},
        )
        assert resp.status_code == 200, resp.text
        with db.get_sessionmaker()() as session:
            records = session.execute(select(TransactionVoid)).scalars().all()
        assert len(records) == 2
        assert sorted(r.restored_at is None for r in records) == [False, True]
        assert _balance(client, dup.account) == before + Decimal("12.99")

    def test_a_duplicate_the_first_sync_brought_is_taken_out_of_the_starting_balance(
        self, harness: FeedHarness
    ) -> None:
        first = _row(6, "-12.99", "STREAMCO")
        again = _row(5, "-12.99", "STREAMCO 0423")
        harness.use_payload(payload_of([first, again], balance="1000.00"))
        cid = harness.connect()
        account = _map_with_starting_balance(harness, cid)
        client = harness.client
        # The starting balance absorbed the duplicate: the ledger agrees.
        assert _difference(client, account) == 0
        starting = _starting_amount(account)
        assert starting is not None
        items = _items(client, account)
        first_id = _by_description(items, "STREAMCO")["id"]
        again_id = _by_description(items, "STREAMCO 0423")["id"]
        resp = client.post(
            f"/transactions/{again_id}/void",
            json={"reason": "duplicate", "duplicate_of": first_id},
        )
        assert resp.status_code == 200, resp.text
        # Still agrees with the bank: the starting balance gave it up.
        assert _difference(client, account) == 0
        assert _starting_amount(account) == starting - Decimal("12.99")
        assert client.post(f"/transactions/{again_id}/restore").status_code == 200
        assert _difference(client, account) == 0
        assert _starting_amount(account) == starting


class TestVoidedPending:
    def test_restore_moves_the_hash_and_the_bank_posting_takes_it_over(
        self, harness: FeedHarness
    ) -> None:
        pending = _row(2, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([pending]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (row,) = [i for i in _items(client, account) if i["status"] == "pending"]
        # A pending takes no reason.
        resp = client.post(f"/transactions/{row['id']}/void")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "void" and resp.json()["void_id"]
        held = client.get(f"/transactions/{row['id']}").json()["content_hash"]
        assert held
        # Restored: a clone, pending again, holding the hash.
        resp = client.post(f"/transactions/{row['id']}/restore")
        assert resp.status_code == 200, resp.text
        clone = resp.json()
        assert clone["id"] != row["id"] and clone["status"] == "pending"
        assert clone["content_hash"] == held
        assert client.get(f"/transactions/{row['id']}").json()["content_hash"] is None
        # The bank posts it under the same identity (decision 70): the posted
        # row takes the identity over and supersedes the clone.
        posted = {k: v for k, v in pending.items() if k != "pending"}
        harness.use_payload(payload_of([posted]))
        stats = harness.sync(cid)
        assert stats["imported"] == 1 and stats["voided_pendings"] == 1
        live = _items(client, account)
        (now_posted,) = [i for i in live if i["description"] == "FUEL STOP"]
        assert now_posted["status"] == "posted"
        detail = client.get(f"/transactions/{clone['id']}").json()
        assert detail["status"] == "void" and detail["superseded_by"] == now_posted["id"]


# --------------------------------------------------------------------------
# Service level
# --------------------------------------------------------------------------


@pytest.fixture
def token(clean_db: None, db_session: Session) -> ApiToken:
    user = User(email=f"void_{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    db_session.flush()
    row = ApiToken(
        user_id=user.id,
        name=f"tok_{uuid.uuid4().hex[:8]}",
        token_hash=uuid.uuid4().hex,
        scopes=["read", "write"],
        kind="session",
    )
    db_session.add(row)
    db_session.flush()
    return row


class _Book:
    """A checking account and a card, a category, and helpers for bank rows."""

    def __init__(self, session: Session) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.session = session
        self.checking = ledger.create_account(
            session,
            name=f"Checking {suffix}",
            type_="checking",
            path=f"assets.chk_{suffix}",
            actor_token_id=None,
        )
        self.card = ledger.create_account(
            session,
            name=f"Card {suffix}",
            type_="credit_card",
            path=f"liabilities.card_{suffix}",
            actor_token_id=None,
        )
        self.category = ledger.ensure_category_path(
            session, f"expenses.subs_{suffix}", actor_token_id=None
        )
        # A fetch to name, so the rows read as bank-sync rows (decision 45).
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        self.fetch = RawFetch(
            connection_id=connection.id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt_json({"accounts": []}),
        )
        session.add(self.fetch)
        session.flush()

    def bank(
        self,
        amount: str,
        *,
        days_ago: int = 5,
        account: Account | None = None,
        payee: str = "Streamco",
        uncategorized: bool = False,
        status: core.Status = core.Status.POSTED,
    ) -> Transaction:
        category = (
            importer._uncategorized(self.session, income=Decimal(amount) > 0)
            if uncategorized
            else self.category
        )
        return ledger.create_flat_transaction(
            self.session,
            account_ref=str((account or self.checking).id),
            category_ref=str(category.id),
            amount=Decimal(amount),
            date=today() - timedelta(days=days_ago),
            payee_name=payee,
            description=f"{payee.upper()} {uuid.uuid4().hex[:4]}",
            requested_status=status,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=self.fetch.id,
            content_hash=f"void-{uuid.uuid4().hex}",
        )

    def balance(self, account: Account | None = None) -> Decimal:
        target = account or self.checking
        return ledger.account_balances(self.session, [target.id]).get(target.id, Decimal(0))


def _void(session: Session, tx: Transaction, token: ApiToken, **kw: Any) -> voids.VoidOutcome:
    kw.setdefault("reason", "other")
    if kw["reason"] == "other":
        kw.setdefault("note", "synthetic test row")
    return voids.void(session, tx_id=tx.id, token=token, **kw)


class TestReasons:
    def test_a_posted_row_needs_a_reason(self, db_session: Session, token: ApiToken) -> None:
        book = _Book(db_session)
        tx = book.bank("-12.99")
        with pytest.raises(LedgerError, match="needs a reason"):
            voids.void(db_session, tx_id=tx.id, token=token)
        with pytest.raises(LedgerError, match="needs a note"):
            voids.void(db_session, tx_id=tx.id, token=token, reason="other")
        with pytest.raises(LedgerError, match="needs duplicate_of"):
            voids.void(db_session, tx_id=tx.id, token=token, reason="duplicate")
        with pytest.raises(LedgerError, match="goes with reason=duplicate"):
            voids.void(
                db_session,
                tx_id=tx.id,
                token=token,
                reason="information_only",
                duplicate_of=tx.id,
            )
        outcome = voids.void(db_session, tx_id=tx.id, token=token, reason="information_only")
        assert outcome.reason == "information_only" and outcome.voided_id is not None

    def test_duplicate_of_is_a_live_row_on_the_same_account_for_the_same_amount(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        first = book.bank("-12.99", days_ago=6)
        again = book.bank("-12.99", days_ago=5)
        other_amount = book.bank("-13.99", days_ago=5)
        far = book.bank("-12.99", days_ago=20)
        on_card = book.bank("-12.99", days_ago=5, account=book.card)

        def refused(target: Transaction, match: str) -> None:
            with pytest.raises(LedgerError, match=match):
                voids.void(
                    db_session,
                    tx_id=again.id,
                    token=token,
                    reason="duplicate",
                    duplicate_of=target.id,
                )

        refused(again, "names the row itself")
        refused(other_amount, "same account for the same amount")
        refused(on_card, "same account for the same amount")
        refused(far, "more than 7 days")
        # A corrected row is no live row: name the row that stands now.
        replacement = ledger.update_transaction(
            db_session, tx_id=first.id, token=token, description="Streamco renamed"
        )
        refused(first, "not a live row")
        outcome = voids.void(
            db_session,
            tx_id=again.id,
            token=token,
            reason="duplicate",
            duplicate_of=replacement.id,
        )
        # The voided row is no duplicate_of target for another void.
        third = book.bank("-12.99", days_ago=4)
        assert outcome.voided_id is not None
        with pytest.raises(LedgerError, match=r"not a live row|itself voided"):
            voids.void(
                db_session,
                tx_id=third.id,
                token=token,
                reason="duplicate",
                duplicate_of=outcome.voided_id,
            )


class TestGuards:
    def test_each_refusal_names_what_to_do(self, db_session: Session, token: ApiToken) -> None:
        book = _Book(db_session)
        # A corrected original: void the row that stands now.
        corrected = book.bank("-20.00")
        head = ledger.update_transaction(
            db_session, tx_id=corrected.id, token=token, description="renamed"
        )
        with pytest.raises(LedgerError, match=f"void the row that stands for it now, {head.id}"):
            _void(db_session, corrected, token)
        # A reversal leg.
        reversal = db_session.execute(
            select(Transaction).where(Transaction.reverses_id == corrected.id)
        ).scalar_one()
        with pytest.raises(LedgerError, match="reversal leg"):
            _void(db_session, reversal, token)
        # A transfer: convert it back (or unlink it) first.
        transfer = ledger.create_transfer(
            db_session,
            from_account_ref=str(book.checking.id),
            to_account_ref=str(book.card.id),
            amount=Decimal("100.00"),
            date=today() - timedelta(days=3),
            requested_status=core.Status.POSTED,
            token=token,
        )
        with pytest.raises(LedgerError, match="a transfer is not voided"):
            _void(db_session, transfer, token)
        # A split: remove the split first.
        from purser import splits

        split_row = book.bank("-50.00")
        other_line = ledger.ensure_category_path(
            db_session, "expenses.other_line", actor_token_id=None
        )
        split = splits.split_transaction(
            db_session,
            tx_id=split_row.id,
            lines=[
                splits.LineInput(target=book.category.path, amount=Decimal("-30.00")),
                splits.LineInput(target=other_line.path, amount=Decimal("-20.00")),
            ],
            token=token,
        )
        split_head = db_session.get(Transaction, uuid.UUID(split["transaction_id"]))
        assert split_head is not None
        with pytest.raises(LedgerError, match="remove the split first"):
            _void(db_session, split_head, token)
        # A closed account's row.
        closed = book.bank("-5.00", account=book.card)
        db_session.flush()
        book.card.closed_at = now()
        db_session.flush()
        with pytest.raises(LedgerError, match="closed"):
            _void(db_session, closed, token)
        book.card.closed_at = None
        db_session.flush()
        # Already voided: restore it to undo that.
        once = book.bank("-7.00")
        outcome = _void(db_session, once, token)
        with pytest.raises(LedgerError, match="already voided"):
            _void(db_session, once, token)
        zero = db_session.get(Transaction, outcome.voided_id)
        assert zero is not None
        with pytest.raises(LedgerError, match=r"corrected|already voided"):
            _void(db_session, zero, token)

    def test_a_matched_row_is_refused_with_the_match_remedy(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        bill = ledger.create_flat_transaction(
            db_session,
            account_ref=str(book.checking.id),
            category_ref=str(book.category.id),
            amount=Decimal("-12.99"),
            date=today() - timedelta(days=5),
            payee_name="Streamco",
            requested_status=core.Status.EXPECTED,
            token=token,
        )
        row = book.bank("-12.99")
        match = matching.manual_match(
            db_session, expected_id=bill.id, posted_id=row.id, token=token
        )
        with pytest.raises(LedgerError, match=f"unmatch match {match.id}"):
            _void(db_session, row, token)

    def test_purser_entries_keep_their_own_undo(self, db_session: Session, token: ApiToken) -> None:
        book = _Book(db_session)
        securities = ledger.securities_account(db_session)
        trade = ledger.create_flat_transaction(
            db_session,
            account_ref=str(book.checking.id),
            category_ref=str(securities.id),
            amount=Decimal("-100.00"),
            date=today() - timedelta(days=2),
            requested_status=core.Status.POSTED,
            origin=core.Origin.SYSTEM,
            token=None,
            system_leg=True,
        )
        with pytest.raises(LedgerError, match="securities trade"):
            _void(db_session, trade, token)
        opening = ledger.opening_balances_account(db_session)
        start = ledger.create_flat_transaction(
            db_session,
            account_ref=str(book.checking.id),
            category_ref=str(opening.id),
            amount=Decimal("500.00"),
            date=today() - timedelta(days=40),
            requested_status=core.Status.POSTED,
            origin=core.Origin.SYSTEM,
            token=None,
            system_leg=True,
        )
        with pytest.raises(LedgerError, match="starting balance"):
            _void(db_session, start, token)

    def test_a_voided_zero_row_refuses_every_edit_until_restored(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        row = book.bank("-9.99")
        outcome = _void(db_session, row, token)
        assert outcome.voided_id is not None
        with pytest.raises(RowChanged, match="voided; restore it first"):
            ledger.update_transaction(
                db_session, tx_id=outcome.voided_id, token=token, description="edited"
            )
        other = ledger.ensure_category_path(db_session, "expenses.elsewhere", actor_token_id=None)
        with pytest.raises(RowChanged, match="voided"):
            ledger.recategorize_posted(
                db_session,
                tx=ledger.get_transaction(db_session, outcome.voided_id),
                category_id=other.id,
                token=None,
                provenance={"source": "test"},
            )
        restored = voids.restore(db_session, tx_id=row.id, token=token)
        assert restored.restored_id is not None
        edited = ledger.update_transaction(
            db_session, tx_id=restored.restored_id, token=token, description="edited"
        )
        assert edited.description == "edited"

    def test_a_reconciled_period_is_allowed_and_flagged(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        row = book.bank("-12.99", days_ago=10)
        book.checking.reconciled_through = today() - timedelta(days=3)
        db_session.flush()
        assert _void(db_session, row, token, dry_run=True).reconciliation_affected is True
        assert _void(db_session, row, token).reconciliation_affected is True


class TestPools:
    def test_the_zero_row_is_in_no_pool(self, db_session: Session, token: ApiToken) -> None:
        book = _Book(db_session)
        # An uncategorized bank row: it needs review until it is voided.
        row = book.bank("-12.99", uncategorized=True)
        assert row.id in review.review_reasons(db_session, [row.id])
        outcome = _void(db_session, row, token, reason="information_only")
        zero = outcome.voided_id
        assert zero is not None
        ids = [row.id, zero]
        assert review.review_reasons(db_session, ids) == {}
        flagged = db_session.execute(
            select(func.count()).select_from(review.flagged_rows().subquery())
        ).scalar_one()
        assert flagged == 0
        # Needs attention counts nothing for it.
        from purser import attention

        tally = attention.summary(db_session)
        assert tally["counted"] == 0, [t for t in tally["types"] if t["count"]]
        assert all(t["count"] == 0 for t in tally["types"] if t["key"] == "uncategorized")
        # Not categorized by the pass, not in the rules' live rows.
        assert zero not in {t.id for t in categorize._uncategorized_rows(db_session)}
        from purser import rules

        live = db_session.execute(select(Transaction.id).where(*rules._live_conditions())).scalars()
        assert zero not in set(live) and row.id not in set(live)
        # Not a bill's candidate, not in the transfer pool, not unmatched.
        candidates = matching._candidates_for(db_session, book.checking.id, row.date)
        assert zero not in {t.id for t in candidates}
        assert zero not in {t.id for t in matching._bank_line_rows(db_session)}
        unmatched = matching.list_unmatched(db_session, direction="posted")
        assert not {r["transaction_id"] for r in unmatched} & set(ids)
        # No recurrence sample.
        history = schedules._history_rows(db_session, today() - timedelta(days=60))
        assert not {t.id for t in history} & set(ids)
        # Not the posted successor of a pending of that amount.
        from purser.feed import reconcile

        pending = book.bank("-12.99", days_ago=4, status=core.Status.PENDING)
        assert reconcile.find_posted_replacement(db_session, pending, book.checking.id) is None
        # And a manual match of it is refused.
        bill = ledger.create_flat_transaction(
            db_session,
            account_ref=str(book.checking.id),
            category_ref=str(book.category.id),
            amount=Decimal("-12.99"),
            date=today() - timedelta(days=5),
            requested_status=core.Status.EXPECTED,
            token=token,
        )
        with pytest.raises(LedgerError):
            matching.manual_match(db_session, expected_id=bill.id, posted_id=zero, token=token)
        assert db_session.execute(select(func.count()).select_from(Match)).scalar_one() == 0

    def test_search_hides_the_zero_row_unless_asked(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        row = book.bank("-12.99")
        outcome = _void(db_session, row, token)
        shown, _ = ledger.search_transactions(db_session, account_ref=str(book.checking.id))
        assert outcome.voided_id not in {t.id for t in shown}
        shown, _ = ledger.search_transactions(
            db_session, account_ref=str(book.checking.id), include_voided=True
        )
        assert outcome.voided_id in {t.id for t in shown}
        assert voids.voided_ids(db_session, [row.id, outcome.voided_id]) == {
            row.id,
            outcome.voided_id,
        }


class TestPendingAndExpected:
    def test_a_pending_void_records_and_restores(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        pending = book.bank("-40.00", status=core.Status.PENDING)
        before = book.balance()
        outcome = voids.void(db_session, tx_id=pending.id, token=token)
        assert outcome.voided_id == pending.id and outcome.void_id is not None
        assert book.balance() == before + Decimal("40.00")
        restored = voids.restore(db_session, tx_id=pending.id, token=token)
        assert restored.restored_id is not None
        clone = db_session.get(Transaction, restored.restored_id)
        assert clone is not None and clone.status == "pending"
        assert book.balance() == before

    def test_an_expected_row_is_skipped_with_no_reason(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        expected = ledger.create_flat_transaction(
            db_session,
            account_ref=str(book.checking.id),
            category_ref=str(book.category.id),
            amount=Decimal("-12.99"),
            date=today() + timedelta(days=5),
            requested_status=core.Status.EXPECTED,
            token=token,
        )
        with pytest.raises(LedgerError, match="skipped, not voided"):
            voids.void(db_session, tx_id=expected.id, token=token, reason="information_only")
        outcome = voids.void(db_session, tx_id=expected.id, token=token)
        assert outcome.void_id is None and outcome.prior_status == "expected"
        assert db_session.get(Transaction, expected.id).status == "void"  # type: ignore[union-attr]


class TestEvents:
    def test_void_and_restore_are_evented_and_audited(
        self, db_session: Session, token: ApiToken
    ) -> None:
        from purser.models import AuditLog, Event

        book = _Book(db_session)
        row = book.bank("-12.99")
        outcome = _void(db_session, row, token)
        restored = voids.restore(db_session, tx_id=row.id, token=token)
        db_session.flush()
        types = [
            e.type
            for e in db_session.execute(
                select(Event).where(Event.type.like("transaction.%")).order_by(Event.at)
            ).scalars()
        ]
        assert "transaction.voided" in types and "transaction.restored" in types
        actions = set(
            db_session.execute(
                select(AuditLog.action).where(
                    AuditLog.action.in_(
                        ["transaction.void", "transaction.void_recorded", "transaction.restore"]
                    )
                )
            ).scalars()
        )
        assert actions == {"transaction.void", "transaction.void_recorded", "transaction.restore"}
        assert outcome.void_id == restored.void_id


class TestDeleteAccount:
    def test_delete_account_takes_its_void_records(
        self, db_session: Session, token: ApiToken
    ) -> None:
        from purser.admin import account_delete

        book = _Book(db_session)
        row = book.bank("-12.99")
        _void(db_session, row, token)
        account_delete.execute_delete(db_session, book.checking, actor_token_id=None)
        db_session.flush()
        left = db_session.execute(
            select(func.count())
            .select_from(TransactionVoid)
            .where(TransactionVoid.account_id == book.checking.id)
        ).scalar_one()
        assert left == 0
        assert not db_session.execute(
            select(Posting.id).where(Posting.account_id == book.checking.id)
        ).first()


class TestMarkedTradeProbe:
    """Carried over from #606: a row marked as a securities trade while its
    account's holdings came from the feed is still the broker's copy of that
    cash after the account switches to holdings entered in Purser, so the
    double-count probe sees it."""

    def test_the_probe_sees_a_marked_row_after_the_switch(
        self, db_session: Session, token: ApiToken
    ) -> None:
        from purser.holdings import cash as trade_cash
        from purser.holdings import service

        suffix = uuid.uuid4().hex[:8]
        account = ledger.create_account(
            db_session,
            name=f"Broker {suffix}",
            type_="brokerage",
            path=f"assets.broker_{suffix}",
            actor_token_id=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        trade = today() - timedelta(days=20)
        while trade.weekday() >= 4:
            trade -= timedelta(days=1)
        category = importer._uncategorized(db_session, income=True)
        row = ledger.create_flat_transaction(
            db_session,
            account_ref=str(account.id),
            category_ref=str(category.id),
            amount=Decimal("500.00"),
            date=trade + timedelta(days=1),
            description="SOLD 10 SYNTH",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"probe-{uuid.uuid4().hex}",
        )
        marked = ledger.update_transaction(
            db_session, tx_id=row.id, token=token, securities_trade=True
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        symbol = f"S{suffix.upper()}"
        position = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("40"),
            as_of=trade - timedelta(days=30),
            token=None,
        ).position
        with pytest.raises(trade_cash.CashAlreadyRecorded, match="marked as a securities trade"):
            service.record_event(
                db_session,
                position_id=position.id,
                kind="sell",
                occurred_on=trade,
                quantity=Decimal("10"),
                price=Decimal("50"),
                token=None,
            )
        # A true-up on equity.securities is no copy, nor is a recorded trade's
        # own cash: force_cash posts it, and a second sale of the same amount
        # finds only the marked row, not Purser's own.
        recorded = service.record_event(
            db_session,
            position_id=position.id,
            kind="sell",
            occurred_on=trade,
            quantity=Decimal("10"),
            price=Decimal("50"),
            force_cash=True,
            token=None,
        )
        found = trade_cash.probe(
            db_session,
            account,
            amount=Decimal("500.00"),
            start=trade,
            end=trade + timedelta(days=7),
        )
        assert found is not None and found.id == marked.id
        assert recorded.transaction_id != marked.id


# --------------------------------------------------------------------------
# Review findings on PR #803 (each was a reviewer's repro)
# --------------------------------------------------------------------------


def _first_sync_duplicate(harness: FeedHarness) -> tuple[str, str, str, str]:
    """The first sync brings one charge twice; the starting balance absorbs
    the duplicate, so the account agrees with the bank (1000.00)."""
    first = _row(6, "-12.99", "STREAMCO")
    again = _row(5, "-12.99", "STREAMCO 0423")
    harness.use_payload(payload_of([first, again], balance="1000.00"))
    cid = harness.connect()
    account = _map_with_starting_balance(harness, cid)
    items = _items(harness.client, account)
    assert _difference(harness.client, account) == 0
    return (
        cid,
        account,
        _by_description(items, "STREAMCO")["id"],
        _by_description(items, "STREAMCO 0423")["id"],
    )


def _categorize(client: TestClient, tx_id: str) -> str:
    resp = client.post(
        "/categories",
        json={"name": "Streaming", "type": "category_expense", "path": "expenses.streaming"},
    )
    assert resp.status_code in (200, 201), resp.text
    resp = client.patch(f"/transactions/{tx_id}", json={"category": "expenses.streaming"})
    assert resp.status_code == 200, resp.text
    head = str(resp.json()["id"])
    assert head != tx_id
    return head


class TestStartingBalanceFollowsTheBankLine:
    """Finding 1: the starting balance gives up a voided row by its bank
    line's first row, and a restore puts back exactly what was taken."""

    def test_categorized_then_voided(self, harness: FeedHarness) -> None:
        _cid, account, first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        starting = _starting_amount(account)
        head = _categorize(client, again_id)
        assert _difference(client, account) == 0
        resp = client.post(
            f"/transactions/{head}/void", json={"reason": "duplicate", "duplicate_of": first_id}
        )
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0
        assert _starting_amount(account) == starting - Decimal("12.99")
        assert client.post(f"/transactions/{again_id}/restore").status_code == 200
        assert _difference(client, account) == 0
        assert _starting_amount(account) == starting

    def test_void_restore_void(self, harness: FeedHarness) -> None:
        _cid, account, first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        body = {"reason": "duplicate", "duplicate_of": first_id}
        assert client.post(f"/transactions/{again_id}/void", json=body).status_code == 200
        assert _difference(client, account) == 0
        resp = client.post(f"/transactions/{again_id}/restore")
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0
        restored = resp.json()["id"]
        assert client.post(f"/transactions/{restored}/void", json=body).status_code == 200
        assert _difference(client, account) == 0

    def test_void_purge_replay_restore(self, harness: FeedHarness) -> None:
        cid, account, first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        resp = client.post(
            f"/transactions/{again_id}/void", json={"reason": "duplicate", "duplicate_of": first_id}
        )
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0
        with db.get_sessionmaker()() as session:
            target = feed_repair.resolve_purge_account(session, "assets.checking")
            feed_repair.execute_purge(
                session, target, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        with db.get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals["voids_reapplied"] == 1
        assert _difference(client, account) == 0
        zero = next(i for i in _items(client, account, include_voided=True) if i["void"])
        assert client.post(f"/transactions/{zero['id']}/restore").status_code == 200
        assert _difference(client, account) == 0


class TestBankRowInEveryPool:
    """Finding 2: a voided row that was corrected first leaves its bank
    line's import row in no pool that reads import rows."""

    def test_categorized_then_voided_is_not_unmatched(self, harness: FeedHarness) -> None:
        _cid, _account, first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        head = _categorize(client, again_id)
        resp = client.post(
            f"/transactions/{head}/void", json={"reason": "duplicate", "duplicate_of": first_id}
        )
        assert resp.status_code == 200, resp.text
        with db.get_sessionmaker()() as session:
            unmatched = matching.list_unmatched(session, direction="posted")
            assert again_id not in {str(r["transaction_id"]) for r in unmatched}
            assert voids.voided_ids(session, [uuid.UUID(again_id)]) == {uuid.UUID(again_id)}

    def test_the_bank_row_is_no_pending_successor(
        self, db_session: Session, token: ApiToken
    ) -> None:
        from purser import lineage
        from purser.feed import reconcile

        book = _Book(db_session)
        row = book.bank("-12.99", days_ago=5, uncategorized=True)
        head = ledger.update_transaction(
            db_session, tx_id=row.id, token=token, category_ref=str(book.category.id)
        )
        _void(db_session, head, token)
        pending = book.bank("-12.99", days_ago=4, status=core.Status.PENDING)
        assert reconcile.find_posted_replacement(db_session, pending, book.checking.id) is None
        assert lineage.open_pending_successors(db_session, [pending.id]) == {}
        unmatched = matching.list_unmatched(db_session, direction="posted")
        assert row.id not in {r["transaction_id"] for r in unmatched}


class TestDuplicateOfAPending:
    """Finding 3: a posted row is never voided as a duplicate of a pending
    (usually that charge posting), so the charge cannot count zero times."""

    def test_refused_and_the_next_sync_pairs_them(self, harness: FeedHarness) -> None:
        pending = _row(3, "-40.00", "FUEL STOP", pending=True)
        posted = _row(2, "-40.00", "FUEL STOP #12")
        harness.use_payload(payload_of([pending, posted]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        items = _items(client, account)
        p = next(i for i in items if i["status"] == "pending")
        r = next(i for i in items if i["status"] == "posted")
        resp = client.post(
            f"/transactions/{r['id']}/void", json={"reason": "duplicate", "duplicate_of": p["id"]}
        )
        assert resp.status_code == 422 and "pending" in resp.text
        harness.use_payload(payload_of([posted]))
        harness.sync(cid)
        live = _items(client, account)
        assert sum(Decimal(i["amount"]) for i in live) == Decimal("-40.00")


class TestPayeeMemory:
    """Finding 4: payee memory counts each row once as it stands now; a
    correction's history and a void's rows add no votes."""

    def test_corrections_and_voids_add_no_votes(self, db_session: Session, token: ApiToken) -> None:
        book = _Book(db_session)
        row = book.bank("-12.99", payee="Streamco")
        assert row.payee_id is not None
        assert categorize.payee_memory(db_session, row.payee_id) is None
        # A recategorization (original + reversal + replacement) is one row.
        other = ledger.ensure_category_path(db_session, "expenses.memory", actor_token_id=None)
        head = ledger.update_transaction(
            db_session, tx_id=row.id, token=token, category_ref=str(other.id)
        )
        assert categorize.payee_memory(db_session, row.payee_id) is None
        # Voided, it counts nothing; one live row of the category is below
        # the threshold either way.
        _void(db_session, head, token)
        assert categorize.payee_memory(db_session, row.payee_id) is None
        second = book.bank("-12.99", payee="Streamco")
        ledger.update_transaction(
            db_session, tx_id=second.id, token=token, category_ref=str(other.id)
        )
        assert categorize.payee_memory(db_session, row.payee_id) is None
        third = book.bank("-12.99", payee="Streamco")
        ledger.update_transaction(
            db_session, tx_id=third.id, token=token, category_ref=str(other.id)
        )
        assert categorize.payee_memory(db_session, row.payee_id) == other.id


class TestRestoreAPostedPending:
    """Finding 5 (and round 2): a voided pending is not restored when the
    bank has since posted its charge under another identity (a row written
    after the void, which no pending claims, while the bank no longer lists
    the pending); a row of that amount that posted before is another charge
    and never blocks the restore."""

    def test_refused_naming_a_row_posted_since(self, harness: FeedHarness) -> None:
        pending = _row(2, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([pending]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (row,) = _items(client, account)
        assert client.post(f"/transactions/{row['id']}/void").status_code == 200
        harness.use_payload(payload_of([_row(1, "-40.00", "FUEL STOP #12")]))
        harness.sync(cid)
        posted = next(i for i in _items(client, account) if i["status"] == "posted")
        resp = client.post(f"/transactions/{row['id']}/restore")
        assert resp.status_code == 422
        assert f"already posted this charge: transaction {posted['id']}" in resp.text

    def test_a_mistaken_void_is_restored_and_the_posting_lands(self, harness: FeedHarness) -> None:
        older = _row(5, "-40.00", "GAS N GO")
        pending = _row(1, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([older, pending]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        p = next(i for i in _items(client, account) if i["status"] == "pending")
        assert client.post(f"/transactions/{p['id']}/void").status_code == 200
        # GAS N GO posted before the pending existed: another charge.
        resp = client.post(f"/transactions/{p['id']}/restore")
        assert resp.status_code == 200, resp.text
        posted = {k: v for k, v in pending.items() if k != "pending"}
        harness.use_payload(payload_of([older, posted]))
        harness.sync(cid)
        assert "FUEL STOP" in [i["description"] for i in _items(client, account)]

    def test_a_voided_pending_posting_under_its_identity_lands_and_says_so(
        self, harness: FeedHarness
    ) -> None:
        """A voided pending never holds back its posted form (decision 174):
        the bank posts it under the same identity, the posted row takes the
        identity over and counts, the void closes as posted, and the person
        is told once (event and whats_new). While still pending, its re-sends
        stay voided (skipped_voided)."""
        from purser import digest
        from purser.models import Event

        pending = _row(1, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([pending]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (p,) = _items(client, account)
        resp = client.post(
            f"/transactions/{p['id']}/void", json={"reason": "other", "note": "not mine"}
        )
        assert resp.status_code == 200, resp.text
        stats = harness.sync(cid)  # the bank still lists it pending
        assert (stats["imported"], stats["skipped_voided"]) == (0, 1)
        assert _items(client, account) == []
        posted = {k: v for k, v in pending.items() if k != "pending"}
        harness.use_payload(payload_of([posted]))
        stats = harness.sync(cid)
        assert (stats["imported"], stats["skipped_voided"]) == (1, 0)
        live = _items(client, account)
        assert [(i["description"], i["status"], i["amount"]) for i in live] == [
            ("FUEL STOP", "posted", "-40.0000")
        ]
        # Nothing counts as voided any more; the pending points at its posting.
        assert _items(client, account, include_voided=True) == live
        detail = client.get(f"/transactions/{p['id']}").json()
        assert detail["superseded_by"] == live[0]["id"] and detail["void"] is None
        resp = client.post(f"/transactions/{p['id']}/restore")
        assert resp.status_code == 422 and f"posted this charge as transaction {live[0]['id']}" in (
            resp.text
        )
        with db.get_sessionmaker()() as session:
            (event,) = session.execute(
                select(Event).where(Event.type == "transaction.void_posted")
            ).scalars()
            assert str(event.entity_id) == live[0]["id"]
            news = digest.whats_new(session)
            assert news["voided_pendings_posted"] == [
                {
                    "transaction_id": live[0]["id"],
                    "voided_pending_id": p["id"],
                    "date": live[0]["date"],
                }
            ]
        # A re-sync tells nobody again and lands nothing more.
        assert harness.sync(cid)["imported"] == 0
        with db.get_sessionmaker()() as session:
            assert (
                len(
                    session.execute(
                        select(Event).where(Event.type == "transaction.void_posted")
                    ).all()
                )
                == 1
            )


class TestNamedAsDuplicateOf:
    """Finding 6: the row a live void names as its duplicate_of is not
    voided too (neither would count)."""

    def test_refused_until_the_other_is_restored(
        self, db_session: Session, token: ApiToken
    ) -> None:
        book = _Book(db_session)
        first = book.bank("-12.99", days_ago=6)
        again = book.bank("-12.99", days_ago=5)
        voids.void(
            db_session, tx_id=again.id, token=token, reason="duplicate", duplicate_of=first.id
        )
        with pytest.raises(LedgerError, match="leave neither counted"):
            voids.void(db_session, tx_id=first.id, token=token, reason="information_only")
        voids.restore(db_session, tx_id=again.id, token=token)
        assert voids.void(
            db_session, tx_id=first.id, token=token, reason="information_only"
        ).voided_id


class TestSignChangeOfAVoidedLine:
    """#638 (decision 165) meets the void (decision 174): a bank line a person
    voided whose copy the bank re-sends with its sign flipped never lands as
    new money. The sign-change guard asks THE predicate
    (``voids.voided_ids``): the copy is skipped, counted, and its record and
    card pair say it mirrors a voided row."""

    @staticmethod
    def _sign_rows() -> tuple[Any, Any, Any, Any]:
        from tests import test_sign_changes as sc

        return sc._row, sc._flipped, sc._connected, sc._sync

    def test_a_posted_line_voided_then_resent_flipped(self, harness: FeedHarness) -> None:
        from tests.test_feed import _last_sync_after

        row, flipped, connected, sync = self._sign_rows()
        original = row("a", 3, "-42.00", "STREAMCO 0423")
        cid = connected(harness, [original])
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (held,) = _items(client, account)
        voided = client.post(
            f"/transactions/{held['id']}/void", json={"reason": "information_only"}
        ).json()
        before = len(_items(client, account, include_collapsed=True))
        result = sync(harness, cid, [flipped(original, "b")])
        assert (result["imported"], result["sign_changed"], result["skipped_sign_changed"]) == (
            0,
            1,
            1,
        )
        assert len(_items(client, account, include_collapsed=True)) == before
        (record,) = _last_sync_after()["sign_changes"]
        assert record["voided"] == "true" and record["outcome"] == "skipped"
        assert record["original_id"] == voided["voided_id"]  # the VOID row a person opens
        assert record["bank_row_id"] == held["id"]
        with db.get_sessionmaker()() as session:
            from purser.models import Suggestion

            card = session.execute(
                select(Suggestion).where(Suggestion.kind == "sign_change")
            ).scalar_one()
            assert card.draft["pairs"][0]["voided"] is True

    def test_a_voided_pending_flipped_copy_imports_and_says_voided(
        self, harness: FeedHarness
    ) -> None:
        """A voided pending never holds back its posted form (decision 174),
        so the sign-change guard imports its flipped posted copy, as for an
        open pending, and reports it as mirroring a voided row."""
        from tests.test_feed import _last_sync_after

        row, flipped, connected, sync = self._sign_rows()
        pending = row("p", 2, "-40.00", "FUEL STOP", pending=True)
        cid = connected(harness, [pending])
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (open_row,) = _items(client, account)
        assert client.post(f"/transactions/{open_row['id']}/void").status_code == 200
        posted_copy = {k: v for k, v in flipped(pending, "p2").items() if k != "pending"}
        result = sync(harness, cid, [posted_copy])
        assert (result["imported"], result["sign_changed"], result["skipped_sign_changed"]) == (
            1,
            1,
            0,
        )
        (record,) = _last_sync_after()["sign_changes"]
        assert record["voided"] == "true" and record["outcome"] == "imported"

    def test_after_purge_and_replay_the_reapplied_void_still_skips(
        self, harness: FeedHarness
    ) -> None:
        row, flipped, connected, sync = self._sign_rows()
        original = row("a", 3, "-42.00", "STREAMCO 0423")
        cid = connected(harness, [original])
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (held,) = _items(client, account)
        resp = client.post(f"/transactions/{held['id']}/void", json={"reason": "information_only"})
        assert resp.status_code == 200, resp.text
        assert sync(harness, cid, [flipped(original, "b")])["skipped_sign_changed"] == 1
        with db.get_sessionmaker()() as session:
            target = feed_repair.resolve_purge_account(session, "assets.checking")
            feed_repair.execute_purge(
                session, target, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        with db.get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        # The replay re-lands the line, voids it again, and skips the flipped
        # copy the later fetch carried; a new flipped copy skips too.
        assert totals["voids_reapplied"] == 1 and totals["skipped_sign_changed"] >= 1
        assert _items(client, account) == []
        result = sync(harness, cid, [flipped(original, "c")])
        assert (result["imported"], result["skipped_sign_changed"]) == (0, 1)
        assert _items(client, account) == []

    def test_a_voided_row_explains_no_true_up(self, db_session: Session, token: ApiToken) -> None:
        """#638's suspect_sign names the rows of a fetch that a true-up of
        twice their amount would explain as backwards; a voided row counts
        zero, so it is never named."""
        from purser.feed import trueup

        book = _Book(db_session)
        row = book.bank("-500.00", payee="Contribution")
        found = trueup.suspect_sign(
            db_session, account=book.checking, raw_fetch=book.fetch, difference=Decimal("1000.00")
        )
        assert found == [row.id]
        _void(db_session, row, token)
        assert (
            trueup.suspect_sign(
                db_session,
                account=book.checking,
                raw_fetch=book.fetch,
                difference=Decimal("1000.00"),
            )
            == []
        )


# --------------------------------------------------------------------------
# Review round 2 on PR #803: what the starting balance counted for a line
# --------------------------------------------------------------------------


def _sb_after_late_fetch(harness: FeedHarness, how: str) -> tuple[str, str, str]:
    """A sync, then a refetch or backfill that brings the charge again, then
    the starting balance set through the API: it reads the SYNC fetch, older
    than the one that delivered the duplicate, though it counted it."""
    salary = _row(9, "250.00", "PAYROLL")
    first = _row(6, "-12.99", "STREAMCO")
    again = _row(5, "-12.99", "STREAMCO 0423")
    harness.use_payload(payload_of([salary, first], balance="1000.00"))
    cid = harness.connect()
    harness.map_new(cid, "Demo Checking", "assets.checking")
    harness.sync(cid)
    client = harness.client
    account = _account_id_by_path(client, "assets.checking")
    harness.use_payload(payload_of([salary, first, again], balance="1000.00"))
    if how == "refetch":
        resp = client.post(
            f"/connections/{cid}/refetch",
            json={"start": (today() - timedelta(days=10)).isoformat()},
        )
        assert resp.status_code == 200 and resp.json()["imported"] == 1, resp.text
    else:
        assert harness.backfill(cid, windows=1)["imported"] == 1
    assert client.post(f"/accounts/{account}/starting-balance", json={}).status_code == 200
    assert _difference(client, account) == 0
    items = _items(client, account)
    return (
        account,
        _by_description(items, "STREAMCO")["id"],
        _by_description(items, "STREAMCO 0423")["id"],
    )


class TestWhatTheStartingBalanceCounted:
    @pytest.mark.parametrize("how", ["refetch", "backfill"])
    def test_a_row_a_late_fetch_brought_before_it_was_set(
        self, harness: FeedHarness, how: str
    ) -> None:
        account, first_id, again_id = _sb_after_late_fetch(harness, how)
        client = harness.client
        resp = client.post(
            f"/transactions/{again_id}/void", json={"reason": "duplicate", "duplicate_of": first_id}
        )
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0

    def test_the_amount_it_counted_not_the_corrected_one(self, harness: FeedHarness) -> None:
        _cid, account, _first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        starting = _starting_amount(account)
        resp = client.patch(f"/transactions/{again_id}", json={"amount": "-15.00"})
        assert resp.status_code == 200, resp.text
        head = resp.json()["id"]
        assert _difference(client, account) == Decimal("2.01")
        resp = client.post(f"/transactions/{head}/void", json={"reason": "information_only"})
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0
        assert _starting_amount(account) == starting - Decimal("12.99")
        assert client.post(f"/transactions/{again_id}/restore").status_code == 200
        assert _difference(client, account) == Decimal("2.01")
        assert _starting_amount(account) == starting

    def test_a_pending_counted_then_and_posted_since(self, harness: FeedHarness) -> None:
        salary = _row(9, "250.00", "PAYROLL")
        pending = _row(2, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([salary, pending], balance="1000.00"))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        resp = client.patch(
            f"/accounts/{account}", json={"drift_basis_override": "pending_inclusive"}
        )
        assert resp.status_code == 200, resp.text
        assert client.post(f"/accounts/{account}/starting-balance", json={}).status_code == 200
        assert _difference(client, account) == 0
        posted = {k: v for k, v in pending.items() if k != "pending"}
        harness.use_payload(payload_of([salary, posted], balance="1000.00"))
        harness.sync(cid)
        (row,) = [i for i in _items(client, account) if i["description"] == "FUEL STOP"]
        assert row["status"] == "posted"
        resp = client.post(
            f"/transactions/{row['id']}/void", json={"reason": "other", "note": "test charge"}
        )
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0

    def test_after_a_replay_it_fails_closed_until_the_starting_balance_is_set_again(
        self, harness: FeedHarness
    ) -> None:
        """Known limit: after a purge and a replay, a line the starting
        balance counted is refused until the starting balance is set again
        in place, ONE call (reset), which the refusal names."""
        cid, account, first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        with db.get_sessionmaker()() as session:
            target = feed_repair.resolve_purge_account(session, "assets.checking")
            feed_repair.execute_purge(session, target, since=None, actor_token_id=None)
            session.commit()
        with db.get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        items = _items(client, account)
        first_id = _by_description(items, "STREAMCO")["id"]
        again_id = _by_description(items, "STREAMCO 0423")["id"]
        body = {"reason": "duplicate", "duplicate_of": first_id}
        resp = client.post(f"/transactions/{again_id}/void", json=body)
        assert resp.status_code == 422
        assert "cannot tell what this account's starting balance counted" in resp.text
        assert "with reset true" in resp.text
        starting = _starting_amount(account)
        resp = client.post(f"/accounts/{account}/starting-balance", json={"reset": True})
        assert resp.status_code == 200, resp.text
        assert _starting_amount(account) == starting  # the same ledger: the same figure
        resp = client.post(f"/transactions/{again_id}/void", json=body)
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0

    def test_a_pending_edited_since_fails_closed(self, harness: FeedHarness) -> None:
        pending = _row(2, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([pending], balance="1000.00"))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        assert client.post(f"/accounts/{account}/starting-balance", json={}).status_code == 200
        (row,) = [i for i in _items(client, account) if i["description"] == "FUEL STOP"]
        assert client.patch(f"/transactions/{row['id']}", json={"amount": "-45.00"}).is_success
        posted = {k: v for k, v in pending.items() if k != "pending"}
        harness.use_payload(payload_of([posted], balance="1000.00"))
        harness.sync(cid)
        (now_posted,) = [i for i in _items(client, account) if i["description"] == "FUEL STOP"]
        assert now_posted["status"] == "posted"
        resp = client.post(
            f"/transactions/{now_posted['id']}/void", json={"reason": "information_only"}
        )
        assert resp.status_code == 422 and "pending amount was edited" in resp.text


class TestKeptCopyAfterAReplay:
    """Round 2, item 5: the refusal to void the copy a void kept survives a
    purge and a replay (the record keeps the kept copy's bank hash)."""

    def test_the_kept_copy_stays_unvoidable(self, harness: FeedHarness) -> None:
        cid, account, first_id, again_id = _first_sync_duplicate(harness)
        client = harness.client
        resp = client.post(
            f"/transactions/{again_id}/void", json={"reason": "duplicate", "duplicate_of": first_id}
        )
        assert resp.status_code == 200, resp.text
        with db.get_sessionmaker()() as session:
            target = feed_repair.resolve_purge_account(session, "assets.checking")
            feed_repair.execute_purge(
                session, target, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        with db.get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            assert (
                feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)[
                    "voids_reapplied"
                ]
                == 1
            )
        kept = _by_description(_items(client, account), "STREAMCO")["id"]
        resp = client.post(f"/transactions/{kept}/void", json={"reason": "information_only"})
        assert resp.status_code == 422 and "leave neither counted" in resp.text


# --------------------------------------------------------------------------
# Review round 3 on PR #803
# --------------------------------------------------------------------------


class TestAVoidedPendingNeverHoldsBackItsPosting:
    """Round 3, item 1: two pendings of one charge, one voided as a duplicate
    of the other; whichever identity the bank posts under, exactly one live
    -40.00 is left."""

    @pytest.mark.parametrize("voided", ["FUEL STOP 12", "FUEL STOP"])
    @pytest.mark.parametrize("posts_as", ["FUEL STOP 12", "FUEL STOP"])
    def test_exactly_one_charge_counts(
        self, harness: FeedHarness, voided: str, posts_as: str
    ) -> None:
        rows = {
            "FUEL STOP 12": _row(1, "-40.00", "FUEL STOP 12", pending=True),
            "FUEL STOP": _row(1, "-40.00", "FUEL STOP", pending=True),
        }
        harness.use_payload(payload_of(list(rows.values())))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        items = _items(client, account)
        kept = next(d for d in rows if d != voided)
        resp = client.post(
            f"/transactions/{_by_description(items, voided)['id']}/void",
            json={"reason": "duplicate", "duplicate_of": _by_description(items, kept)["id"]},
        )
        assert resp.status_code == 200, resp.text
        posted = {k: v for k, v in rows[posts_as].items() if k != "pending"}
        harness.use_payload(payload_of([posted]))
        harness.sync(cid)
        live = _items(client, account)
        assert [(i["status"], i["amount"]) for i in live] == [("posted", "-40.0000")]

    def test_a_voided_pending_never_posted_stays_voided(self, harness: FeedHarness) -> None:
        pending = _row(1, "-40.00", "FUEL STOP", pending=True)
        harness.use_payload(payload_of([pending]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        client = harness.client
        account = _account_id_by_path(client, "assets.checking")
        (p,) = _items(client, account)
        assert client.post(f"/transactions/{p['id']}/void").status_code == 200
        for _ in range(2):
            assert harness.sync(cid)["skipped_voided"] == 1
        harness.use_payload(payload_of([]))  # the bank drops it
        harness.sync(cid)
        assert _items(client, account) == []
        (shown,) = _items(client, account, include_voided=True)
        assert shown["id"] == p["id"] and shown["void"] is not None


class TestTheOneCallRemedy:
    """Round 3, item 2: the remedy a refused void names is one call, reset;
    on a reconciled account it is refused, changing nothing, when it would
    move the reconciled balance, and so is a plain DELETE."""

    def test_reconciled_and_the_figure_would_move(self, harness: FeedHarness) -> None:
        _cid, account, _first_id, _again_id = _first_sync_duplicate(harness)
        client = harness.client
        balance = client.get(f"/accounts/{account}").json()["bank_snapshot"]["comparison"][
            "pending_inclusive_balance"
        ]
        resp = client.post(
            f"/accounts/{account}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": balance},
        )
        assert resp.status_code == 200, resp.text
        # The ledger moves since the starting balance was set: a person
        # enters a charge by hand.
        resp = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.uncategorized",
                "amount": "-5.00",
                "date": today().isoformat(),
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        starting = _starting_amount(account)
        before = _balance(client, account)
        resp = client.post(f"/accounts/{account}/starting-balance", json={"reset": True})
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["code"] == "reconciled" and "nothing was changed" in detail["message"]
        # No amount in it (a refusal is not scrubbed by withhold).
        assert starting is not None and f"{abs(starting):.2f}" not in detail["message"]
        resp = client.delete(f"/accounts/{account}/starting-balance")
        assert resp.status_code == 422 and resp.json()["detail"]["code"] == "reconciled"
        assert "reset true" in resp.json()["detail"]["message"]
        assert "force=true" in resp.json()["detail"]["message"]
        assert _starting_amount(account) == starting
        assert _balance(client, account) == before

    def test_force_removes_it_on_a_reconciled_account(self, harness: FeedHarness) -> None:
        """Fix 1 of round 4: the refusal is the default; force removes it
        anyway (decision 61) and says the reconciliation is affected."""
        _cid, account, _a, _b = _first_sync_duplicate(harness)
        client = harness.client
        balance = client.get(f"/accounts/{account}").json()["bank_snapshot"]["comparison"][
            "pending_inclusive_balance"
        ]
        assert client.post(
            f"/accounts/{account}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": balance},
        ).is_success
        starting = _starting_amount(account)
        assert starting is not None and starting != 0
        before = _balance(client, account)
        resp = client.delete(f"/accounts/{account}/starting-balance")
        assert resp.status_code == 422 and resp.json()["detail"]["code"] == "reconciled"
        resp = client.delete(
            f"/accounts/{account}/starting-balance", params={"force": "true", "dry_run": "true"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["reconciliation_affected"] is True
        assert _starting_amount(account) == starting
        resp = client.delete(f"/accounts/{account}/starting-balance", params={"force": "true"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "removed" and body["reconciliation_affected"] is True
        assert _balance(client, account) == before - starting
        assert _starting_amount(account) is None

    def test_reconciled_after_a_replay_resets_in_place(self, harness: FeedHarness) -> None:
        """The reviewer's case: reconciled after the starting balance was set,
        then a purge and a replay. The same ledger gives the same figure, so
        the reset is allowed on the reconciled account and the void goes
        through with the account still on the bank's balance."""
        cid, account, _a, _b = _first_sync_duplicate(harness)
        client = harness.client
        balance = client.get(f"/accounts/{account}").json()["bank_snapshot"]["comparison"][
            "pending_inclusive_balance"
        ]
        assert client.post(
            f"/accounts/{account}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": balance},
        ).is_success
        with db.get_sessionmaker()() as session:
            target = feed_repair.resolve_purge_account(session, "assets.checking")
            feed_repair.execute_purge(session, target, since=None, actor_token_id=None)
            session.commit()
        with db.get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert client.delete(f"/accounts/{account}/starting-balance").status_code == 422
        resp = client.post(f"/accounts/{account}/starting-balance", json={"reset": True})
        assert resp.status_code == 200, resp.text
        items = _items(client, account)
        resp = client.post(
            f"/transactions/{_by_description(items, 'STREAMCO 0423')['id']}/void",
            json={
                "reason": "duplicate",
                "duplicate_of": _by_description(items, "STREAMCO")["id"],
            },
        )
        assert resp.status_code == 200, resp.text
        assert _difference(client, account) == 0


class TestRefusalsNameNoAmount:
    """A refusal is not scrubbed by a call's withhold (minimal disclosure),
    so the duplicate_of refusal names rows, never an amount."""

    def test_the_wrong_amount_refusal(self, db_session: Session, token: ApiToken) -> None:
        book = _Book(db_session)
        row = book.bank("-12.99", days_ago=5)
        other = book.bank("-13.99", days_ago=5)
        with pytest.raises(LedgerError) as caught:
            voids.void(
                db_session, tx_id=row.id, token=token, reason="duplicate", duplicate_of=other.id
            )
        assert "12.99" not in str(caught.value) and "13.99" not in str(caught.value)
