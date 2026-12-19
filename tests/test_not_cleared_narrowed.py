"""The not-cleared set reads less and answers the same (#1432).

``clearing.balance_sides`` (the account detail's bank comparison and the
register's Not cleared view) leaves out in SQL the rows whose side
``classify`` can only call cleared: before, the bank rows the feed sent
posted; now also those rows once corrected by the categorize pass, whose
replacement carries no fetch. ``clearing._posted_sightings`` skips the
fetches no locally posted row can show in. Both are checked against a
reference: every live row of the account classified, and every fetch
scanned, on a synthetic ledger with every kind of row
(``tests/register_scale_seed.py`` at a small size) plus a row corrected
twice and a locally posted row later corrected. Synthetic data only.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import or_, select, true, update
from sqlalchemy.orm import Session, aliased

from purser import clearing, clock, db, hand_entries, ledger, lineage, merges
from purser.core import ledger as core
from purser.feed import envelope, providers
from purser.models import Account, Posting, RawFetch, Transaction
from tests.register_scale_seed import seed


def _reference_sides(
    session: Session, account: Account, today: date
) -> dict[clearing.SideKey, clearing.Side]:
    """``balance_sides`` with no narrowing: every live row of the account
    from its coverage on, classified."""
    starts = {account.id: merges.coverage(session, account).start}
    start = starts[account.id]
    on_account = (
        select(Posting.transaction_id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account.id,
            Transaction.date <= today,
            Transaction.date >= start if start is not None else true(),
        )
    )
    rows = list(
        session.scalars(
            select(Transaction)
            .where(
                Transaction.id.in_(on_account),
                Transaction.superseded_by.is_(None),
                or_(Transaction.status.in_(clearing.COUNTED), hand_entries.hand_entry_clause()),
                lineage.chain_head_clause(),
            )
            .options(clearing._LEDGER_FIELDS, clearing._POSTINGS)
        )
    )
    return {
        key: side
        for key, side in clearing.classify(session, rows, today, coverage=starts).items()
        if key[1] in starts and side.mark.status != "cleared"
    }


def _reference_sightings(session: Session, rows: list[Transaction]) -> dict[uuid.UUID, date]:
    """Every fetch from the earliest row's, scanned in order (the read
    before #1432)."""
    wanted = {row.content_hash: row for row in rows if row.content_hash}
    origins = {
        raw.id: raw
        for raw in session.scalars(
            select(RawFetch).where(RawFetch.id.in_([r.source_fetch_id for r in rows]))
        )
    }
    found: dict[uuid.UUID, date] = {}
    earliest = min(raw.fetched_at for raw in origins.values())
    # This ledger's connection only: raw_fetches is append-only, so fetches
    # an earlier test archived in this database stay.
    connections = {raw.connection_id for raw in origins.values()}
    for fetch in session.scalars(
        select(RawFetch)
        .where(RawFetch.fetched_at >= earliest, RawFetch.connection_id.in_(connections))
        .order_by(RawFetch.fetched_at, RawFetch.id)
    ):
        provider = providers.of_fetch(fetch)
        for account in envelope.load(fetch).get("accounts") or []:
            if not account.get("transactions"):
                continue
            for bank_row, identity in zip(
                account["transactions"], provider.row_identities(account), strict=True
            ):
                row = wanted.get(identity)
                if (
                    row is not None
                    and fetch.fetched_at >= origins[row.source_fetch_id].fetched_at
                    and not bank_row.get("pending")
                    and row.id not in found
                ):
                    found[row.id] = envelope.row_time(bank_row).date()
    return found


def _correct(session: Session, tx: Transaction, category: str) -> Transaction:
    replacement = ledger.recategorize_posted(
        session,
        tx=tx,
        category_id=ledger.resolve_account(session, category).id,
        token=None,
        provenance={"source": "rule"},
    )
    session.flush()
    return replacement


def _bank_rows(session: Session, account: Account, n: int) -> list[Transaction]:
    """``n`` posted feed rows on ``account`` nothing corrected, newest first."""
    later = aliased(Transaction)
    return list(
        session.scalars(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status == "posted",
                Transaction.source_fetch_id.is_not(None),
                Transaction.reverses_id.is_(None),
                ~select(later.id).where(later.reverses_id == Transaction.id).exists(),
            )
            .order_by(Transaction.date.desc(), Transaction.id)
            .limit(n)
        )
    )


def _shapes(session: Session, seeded: Any) -> None:
    """The rows the narrowing must tell apart (#1503 review): each a one-hop
    correction of a bank row, or a file row, shaped as the services leave it."""
    big, other = seeded.big, seeded.others[0]
    spending = ledger.resolve_account(session, "expenses.bench_spending")
    split_row, converted, moved, cloned, gone = _bank_rows(session, big, 5)

    def amount_of(tx: Transaction) -> Decimal:
        return next(Decimal(p.amount) for p in tx.postings if p.account_id == big.id)

    def correct(tx: Transaction, legs: list[tuple[Any, Decimal]], **kw: Any) -> None:
        ledger.reverse_and_replace_with_specs(
            session,
            tx=tx,
            token=None,
            replacement_specs=[
                core.PostingSpec(account_id=a, amount=amt, currency="USD") for a, amt in legs
            ],
            **kw,
        )
        session.flush()

    # A split of the account (split_account_id is the account) with a line
    # on another account.
    amount = amount_of(split_row)
    correct(
        split_row,
        [(big.id, amount), (spending.id, -amount / 2), (other.id, -(amount - amount / 2))],
        split_account_id=big.id,
    )
    # A bank row converted to a transfer by a correction.
    amount = amount_of(converted)
    correct(converted, [(big.id, amount), (other.id, -amount)])
    # A correction that moved the bank leg to another account.
    amount = amount_of(moved)
    correct(moved, [(other.id, amount), (spending.id, -amount)])
    # An unlinked original's clone (its fetch inherited), then corrected.
    amount = amount_of(cloned)
    clone = ledger.create_flat_transaction(
        session,
        account_ref=big.path,
        category_ref="expenses.uncategorized",
        amount=amount,
        date=cloned.date,
        requested_status=core.Status.POSTED,
        origin=core.Origin.IMPORT,
        token=None,
        source_fetch_id=cloned.source_fetch_id,
        content_hash=uuid.uuid4().hex,
    )
    session.flush()
    session.execute(
        update(Transaction)
        .where(Transaction.id == cloned.id)
        .values(status="void", superseded_by=clone.id)
    )
    _correct(session, clone, "expenses.bench_spending")
    # A posted manual transaction corrected: no fetch anywhere in its chain.
    manual = session.scalars(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == big.id,
            Transaction.origin == "human",
            Transaction.status == "posted",
        )
        .limit(1)
    ).one()
    _correct(session, manual, "expenses.uncategorized")
    # A pending file-import row a bank row was carried into.
    file_row = ledger.create_flat_transaction(
        session,
        account_ref=big.path,
        category_ref="expenses.bench_spending",
        amount=amount_of(gone),
        date=gone.date,
        requested_status=core.Status.PENDING,
        origin=core.Origin.IMPORT,
        token=None,
        content_hash=uuid.uuid4().hex,
    )
    session.flush()
    session.execute(
        update(Transaction)
        .where(Transaction.id == gone.id)
        .values(status="void", superseded_by=file_row.id)
    )
    session.flush()


@pytest.mark.timeout(600)  # the seed writes five years of fetches
def test_the_narrowed_reads_answer_as_every_row_classified(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with db.get_sessionmaker()() as session:
        seeded = seed(session, big=2_000, mid=1_000, others=3, small=60, fetches_per_day=1)
        # A replacement corrected again, and a locally posted row corrected.
        reversal = aliased(Transaction)
        replacement = session.scalars(
            select(Transaction)
            .join(reversal, reversal.id == Transaction.reverses_id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == seeded.big.id,
                Transaction.status == "posted",
                Transaction.is_reversal.is_(False),
            )
            .limit(1)
        ).one()
        _correct(session, replacement, "expenses.uncategorized")
        local = session.scalars(
            select(Transaction).where(clearing.locally_posted_clause()).limit(1)
        ).one()
        _correct(session, local, "expenses.bench_spending")
        _shapes(session, seeded)
        latest = session.scalars(
            select(RawFetch).order_by(RawFetch.fetched_at.desc()).limit(1)
        ).one()
        pending = ledger.create_flat_transaction(
            session,
            account_ref=seeded.big.path,
            category_ref="expenses.uncategorized",
            amount=Decimal("-41.17"),
            date=clock.ledger_today(),
            description="SYNTHETIC PENDING PURCHASE",
            requested_status=core.Status.PENDING,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=latest.id,
            content_hash=uuid.uuid4().hex,
        )
        session.commit()
    # A pending a person posts while the bank still sends it pending, then
    # corrected: its side stays pending (the bank has not posted it).
    response = admin_client.post(f"/transactions/{pending.id}/post")
    assert response.status_code == 200, response.text
    with db.get_sessionmaker()() as session:
        posted = session.get(Transaction, uuid.UUID(response.json()["id"]))
        assert posted is not None and posted.status == "posted"
        _correct(session, posted, "expenses.bench_spending")
        session.commit()

    today = clock.ledger_today()
    with db.get_sessionmaker()() as session:
        for account in session.scalars(select(Account).where(Account.connection_id.is_not(None))):
            sides = clearing.balance_sides(session, [account], today)
            assert sides == _reference_sides(session, account, today), account.path
            if account.id == seeded.big.id:
                assert any(side.mark.status == "pending" for side in sides.values())
        locally = list(session.scalars(select(Transaction).where(clearing.locally_posted_clause())))
        assert len(locally) >= 10
        pairs: list[tuple[Transaction, Any]] = [(row, row.content_hash) for row in locally]
        assert clearing._posted_sightings(session, pairs) == _reference_sightings(session, locally)

    # The account detail and the Not cleared view read with the narrowed set
    # answer as they do with the reference.
    def reads() -> list[Any]:
        out: list[Any] = []
        for account in (seeded.big, seeded.mid):
            detail = admin_client.get(f"/accounts/{account.id}")
            assert detail.status_code == 200, detail.text
            page = admin_client.get(
                "/transactions",
                params={"account": str(account.id), "status": "unmatched", "limit": 200},
            )
            assert page.status_code == 200, page.text
            out += [detail.json()["bank_snapshot"], page.json()["total"]]
            out += [row["id"] for row in page.json()["items"]]
        return out

    def reference(session: Session, accounts: list[Account], today: date) -> Any:
        return {
            key: side
            for account in accounts
            for key, side in _reference_sides(session, account, today).items()
        }

    narrowed = reads()
    monkeypatch.setattr(clearing, "balance_sides", reference)
    assert reads() == narrowed
    assert narrowed[1] > 0
