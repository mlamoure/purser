"""A synthetic years-long ledger for register read benchmarks (#1491, #1432-#1434).

Two bank-fed checking accounts carry what an account holds after years of
use: a big one (50,000 register rows) and a mid-sized one (6,000), each over
five years:

- a file-import history before the feed (origin import, no fetch; some of
  it on ``expenses.uncategorized``, which needs no review);
- feed rows (most posted, the last days' half pending), about 85% of them
  corrected by the categorize pass (the original on
  ``expenses.uncategorized``, its reversal and a replacement on a category,
  as ``tx_update`` writes them, with the categorize audit row the register's
  provenance reads), the newest few hundred left uncategorized (they need
  review), and a few pendings a person posted before the bank did (the
  ``transaction.posted`` event after the row's creation);
- transfers to the other accounts, linked (one row with two real legs and
  the two void bank rows merged into it) and open (two one-sided bank rows a
  few days apart, the newest inside the 60-day card window);
- manual transactions: open hand entries waiting for their bank row and
  posted rows no bank row backs.

Twenty other accounts carry plain feed rows. The connection was fetched four
times a day for four years: every fetch archives a real encrypted SimpleFIN
payload with the last three days of both checking accounts' rows, each row
with the identity the importer stores (``content_hash``), pending in a fetch
on its own day and posted after (a locally posted row two days later).

Descriptions, payees and audit payloads go through the columns' own
encryption. Rows are written in bulk (Core inserts, not the services), so
the shapes mirror what the services write; the transfer cards come from a
real ``transfers.sync_candidate_suggestions`` pass. Amounts are exact cents
derived from the row number: every run builds the same ledger. Synthetic
names only.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import insert, text
from sqlalchemy.orm import Session

from purser import balances, crypto, ledger, transfers
from purser.feed.importer import UNCATEGORIZED_EXPENSE
from purser.feed.providers import simplefin
from purser.ledger.accounts import resolve_account
from purser.ledger.errors import NotFoundError
from purser.ledger.payees import resolve_payee
from purser.models import (
    Account,
    AuditLog,
    Connection,
    Event,
    Posting,
    RawFetch,
    Transaction,
)
from tests.conftest import today

DAYS = 365 * 5
FEED_DAYS = 365 * 4
FETCHES_PER_DAY = 4
FETCH_REACH_DAYS = 3
CHUNK = 5_000
TEXTS = [f"SYNTHETIC POS PURCHASE {i:03d} CARD 1111" for i in range(50)]


@dataclass
class Seeded:
    big: Account
    mid: Account
    others: list[Account]
    rows: int


@dataclass
class _FeedRow:
    account: Account
    day: date
    amount: Decimal
    description: str
    pending: bool  # still pending in the ledger
    locally_posted: bool = False
    content_hash: str = ""
    tx_id: uuid.UUID = field(default_factory=uuid.uuid4)


def _category(session: Session, path: str, type_: str) -> Account:
    try:
        return resolve_account(session, path)
    except NotFoundError:
        return ledger.create_account(
            session,
            name=path.rsplit(".", 1)[-1].title(),
            type_=type_,
            path=path,
            actor_token_id=None,
        )


def _amount(g: int) -> Decimal:
    """A spend in exact cents, or every twentieth row a round deposit."""
    if g % 20 == 17:
        return Decimal((g * 31 % 300) + 1) * 10
    return -Decimal((g * 7919) % 20000 + 100) / 100


def _epoch(day: date, hour: int = 12) -> int:
    return int(datetime.combine(day, time(hour), tzinfo=UTC).timestamp())


class _Writer:
    """Buffers rows and writes them in chunks with Core inserts."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.tx: list[dict[str, Any]] = []
        self.postings: list[dict[str, Any]] = []
        self.audit: list[dict[str, Any]] = []

    def row(
        self,
        *,
        day: date,
        status: str,
        origin: str,
        legs: list[tuple[uuid.UUID, Decimal]],
        fetch: uuid.UUID | None = None,
        payee: uuid.UUID | None = None,
        description: str | None = None,
        stable_id: uuid.UUID | None = None,
        reverses_id: uuid.UUID | None = None,
        is_reversal: bool = False,
        superseded_by: uuid.UUID | None = None,
        content_hash: str | None = None,
        tx_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        tx_id = tx_id or uuid.uuid4()
        self.tx.append(
            {
                "id": tx_id,
                "stable_id": stable_id or tx_id,
                "date": day,
                "status": status,
                "origin": origin,
                "source_fetch_id": fetch,
                "payee_id": payee,
                "description_enc": description,
                "reverses_id": reverses_id,
                "is_reversal": is_reversal,
                "superseded_by": superseded_by,
                "content_hash": content_hash,
            }
        )
        for account_id, amount in legs:
            self.postings.append(
                {
                    "transaction_id": tx_id,
                    "account_id": account_id,
                    "amount": amount,
                    "currency": "USD",
                }
            )
        if len(self.tx) >= CHUNK:
            self.flush()
        return tx_id

    def categorized(self, original: uuid.UUID, replacement: uuid.UUID) -> None:
        """The categorize pass's audit row, which the register's provenance reads."""
        self.audit.append(
            {
                "action": "transaction.categorize",
                "entity_type": "transaction",
                "entity_id": original,
                "replacement_id": replacement,
                "before_after_enc": {
                    "after": {"source": "rule", "replacement_id": str(replacement)}
                },
            }
        )

    def flush(self) -> None:
        if self.tx:
            self.session.execute(insert(Transaction.__table__), self.tx)
            self.tx = []
        if self.postings:
            self.session.execute(insert(Posting.__table__), self.postings)
            self.postings = []
        if self.audit:
            self.session.execute(insert(AuditLog.__table__), self.audit)
            self.audit = []


def _feed_rows(account: Account, count: int, start: date, salt: int) -> list[_FeedRow]:
    """``count`` feed rows over the feed period, oldest first."""
    rows = []
    for g in range(count):
        day = start + timedelta(days=g * FEED_DAYS // count)
        rows.append(
            _FeedRow(
                account=account,
                day=day,
                amount=_amount(g + salt),
                description=TEXTS[(g + salt) % len(TEXTS)],
                pending=day > today() - timedelta(days=FETCH_REACH_DAYS) and g % 2 == 0,
            )
        )
    # A few pendings a person posted before the bank did: one a year ago,
    # the rest in the last two months.
    for back in (365, 50, 40, 30, 20, 10):
        found = next(
            r for r in reversed(rows) if r.day <= today() - timedelta(days=back) and not r.pending
        )
        found.locally_posted = True
    return rows


def _identities(rows: list[_FeedRow]) -> None:
    """Each row's stored identity, as the importer computes it from a payload."""
    by_day: dict[tuple[str, date], list[_FeedRow]] = defaultdict(list)
    for row in rows:
        by_day[(row.account.external_id or "", row.day)].append(row)
    for (external_id, _), day_rows in by_day.items():
        payload = {"id": external_id, "transactions": [_sf(row, pending=False) for row in day_rows]}
        for row, identity in zip(day_rows, simplefin.row_identities(payload), strict=True):
            row.content_hash = identity


def _sf(row: _FeedRow, *, pending: bool) -> dict[str, Any]:
    return {
        "id": f"SYN-{row.tx_id.hex[:12]}",
        "posted": 0 if pending else _epoch(row.day),
        "transacted_at": _epoch(row.day),
        "amount": str(row.amount),
        "description": row.description,
        "pending": pending,
    }


def _fetches(
    session: Session,
    connection: Connection,
    rows: list[_FeedRow],
    start: date,
    per_day: int = FETCHES_PER_DAY,
) -> dict[date, uuid.UUID]:
    """Four fetches a day; returns each day's first fetch, which imported its rows."""
    by_account_day: dict[tuple[str, date], list[_FeedRow]] = defaultdict(list)
    for row in rows:
        by_account_day[(row.account.external_id or "", row.day)].append(row)
    externals = sorted({row.account.external_id or "" for row in rows})
    first: dict[date, uuid.UUID] = {}
    batch: list[dict[str, Any]] = []
    day = start
    while day <= today():
        for n in range(per_day):
            accounts = []
            for external_id in externals:
                transactions = []
                for back in range(FETCH_REACH_DAYS):
                    seen = day - timedelta(days=back)
                    for row in by_account_day.get((external_id, seen), []):
                        pending = row.pending or seen == day
                        if row.locally_posted:
                            pending = (day - row.day).days < 2
                        transactions.append(_sf(row, pending=pending))
                accounts.append(
                    {
                        "id": external_id,
                        "name": "Synthetic checking",
                        "currency": "USD",
                        "balance": "1000.00",
                        "balance-date": _epoch(day, 6 * n),
                        "transactions": transactions,
                    }
                )
            raw_id = uuid.uuid4()
            first.setdefault(day, raw_id)
            batch.append(
                {
                    "id": raw_id,
                    "connection_id": connection.id,
                    "content_hash": raw_id.hex,
                    "payload_enc": crypto.encrypt_json({"accounts": accounts}),
                    "fetched_at": datetime.combine(day, time(6 * n), tzinfo=UTC),
                }
            )
        if len(batch) >= 400:
            session.execute(insert(RawFetch.__table__), batch)
            batch = []
        day += timedelta(days=1)
    if batch:
        session.execute(insert(RawFetch.__table__), batch)
    return first


def _history(
    w: _Writer,
    account: Account,
    size: int,
    *,
    feed: list[_FeedRow],
    fetch_for: dict[date, uuid.UUID],
    others: list[Account],
    payees: list[uuid.UUID],
    spending: Account,
    pay: Account,
    uncategorized: Account,
    start: date,
    feed_start: date,
) -> None:
    def category_of(amount: Decimal) -> uuid.UUID:
        return pay.id if amount > 0 else spending.id

    history = size // 5
    for g in range(history):
        day = start + timedelta(days=g * (DAYS - FEED_DAYS) // history)
        amount = _amount(g)
        category = uncategorized.id if g % 10 < 3 else category_of(amount)
        w.row(
            day=day,
            status="posted",
            origin="import",
            legs=[(account.id, amount), (category, -amount)],
            payee=payees[g % len(payees)],
            description=TEXTS[g % len(TEXTS)],
            content_hash=f"file-{account.id.hex[:8]}-{g}",
        )

    review_tail = 300
    for g, row in enumerate(feed):
        amount = row.amount
        payee = payees[g % len(payees)]
        fetch = fetch_for[row.day]
        if row.pending or row.locally_posted or g >= len(feed) - review_tail or g % 20 >= 17:
            # Pending, posted locally, the newest uncategorized rows (they
            # need review) and the rows a rule categorized at import.
            uncategorized_tail = g >= len(feed) - review_tail and not row.pending
            w.row(
                tx_id=row.tx_id,
                day=row.day,
                status="pending" if row.pending else "posted",
                origin="import",
                legs=[
                    (account.id, amount),
                    (uncategorized.id if uncategorized_tail else category_of(amount), -amount),
                ],
                fetch=fetch,
                payee=payee,
                description=row.description,
                content_hash=row.content_hash,
            )
            continue
        # Categorized by the categorize pass: a correction (tx_update).
        original = w.row(
            tx_id=row.tx_id,
            day=row.day,
            status="posted",
            origin="import",
            legs=[(account.id, amount), (uncategorized.id, -amount)],
            fetch=fetch,
            payee=payee,
            description=row.description,
            content_hash=row.content_hash,
        )
        reversal = w.row(
            day=row.day,
            status="posted",
            origin="system",
            legs=[(account.id, -amount), (uncategorized.id, amount)],
            stable_id=original,
            reverses_id=original,
            is_reversal=True,
            description=f"Reversal of {original}",
        )
        replacement = w.row(
            day=row.day,
            status="posted",
            origin="system",
            legs=[(account.id, amount), (category_of(amount), -amount)],
            stable_id=original,
            reverses_id=reversal,
            payee=payee,
            description=row.description,
        )
        w.categorized(original, replacement)

    # Linked transfers: the transfer and the two bank rows merged into it.
    linked = size // 25
    for g in range(linked):
        day = feed_start + timedelta(days=g * FEED_DAYS // linked)
        other = others[g % len(others)]
        amount = Decimal((g * 13 % 100) + 1) * 25
        transfer = w.row(
            day=day,
            status="posted",
            origin="system",
            legs=[(account.id, -amount), (other.id, amount)],
            description=TEXTS[0],
        )
        for leg_account, signed, side in ((account.id, -amount, "out"), (other.id, amount, "in")):
            w.row(
                day=day,
                status="void",
                origin="import",
                legs=[(leg_account, signed), (uncategorized.id, -signed)],
                fetch=fetch_for[day],
                superseded_by=transfer,
                description=TEXTS[1],
                content_hash=f"link-{account.id.hex[:8]}-{side}-{g}",
            )

    # Open pairs: two one-sided bank rows up to three days apart; the newest
    # thirty inside the card window.
    open_pairs = 100
    for g in range(open_pairs):
        newest = g >= open_pairs - 30
        day = (
            today() - timedelta(days=5 + (open_pairs - 1 - g) * 50 // 30)
            if newest
            else feed_start + timedelta(days=g * (FEED_DAYS - 90) // open_pairs)
        )
        other = others[g % len(others)]
        amount = Decimal(g + 1) * 100 + Decimal(size % 97) / 100 + Decimal("0.01")
        w.row(
            day=day,
            status="posted",
            origin="import",
            legs=[(account.id, -amount), (uncategorized.id, amount)],
            fetch=fetch_for[day],
            description=TEXTS[2],
            content_hash=f"open-{account.id.hex[:8]}-out-{g}",
        )
        w.row(
            day=day + timedelta(days=g % 4),
            status="posted",
            origin="import",
            legs=[(other.id, amount), (uncategorized.id, -amount)],
            fetch=fetch_for[day],
            description=TEXTS[3],
            content_hash=f"open-{account.id.hex[:8]}-in-{g}",
        )

    # Manual transactions: open hand entries waiting for their bank row, and
    # posted rows no bank row backs.
    for g in range(50):
        amount = -(Decimal(g * 37 % 9000 + 500) / 100)
        waiting = g % 5 != 0
        w.row(
            day=today() - timedelta(days=1 + g % 20)
            if waiting
            else feed_start + timedelta(days=g * 29),
            status="expected" if waiting else "posted",
            origin="human",
            legs=[(account.id, amount), (spending.id, -amount)],
            payee=payees[g],
        )


def seed(
    session: Session,
    *,
    big: int = 50_000,
    mid: int = 6_000,
    others: int = 20,
    small: int = 1_500,
    fetches_per_day: int = FETCHES_PER_DAY,
    payee_names: int = 200,
) -> Seeded:
    start = today() - timedelta(days=DAYS)
    feed_start = today() - timedelta(days=FEED_DAYS)
    connection = Connection(provider="simplefin", status="active")
    session.add(connection)
    session.flush()
    checking = [
        ledger.create_account(
            session,
            name=f"Synthetic checking {label}",
            type_="checking",
            path=f"assets.synthetic_checking_{label}",
            connection_id=connection.id,
            external_id=f"SYN-CHECKING-{label.upper()}",
            actor_token_id=None,
        )
        for label in ("big", "mid")
    ]
    other_accounts = [
        ledger.create_account(
            session,
            name=f"Synthetic savings {i}",
            type_="savings",
            path=f"assets.synthetic_savings_{i}",
            connection_id=connection.id,
            external_id=f"SYN-SAVINGS-{i:04d}",
            actor_token_id=None,
        )
        for i in range(others)
    ]
    spending = _category(session, "expenses.bench_spending", "category_expense")
    pay = _category(session, "income.bench_pay", "category_income")
    uncategorized = _category(session, UNCATEGORIZED_EXPENSE, "category_expense")
    payees = [resolve_payee(session, f"Synthetic Merchant {i}").id for i in range(payee_names)]
    session.flush()

    # A fifth of each checking account is file history; the transfers and
    # the manual transactions take their share of the feed period.
    feeds = {
        account.id: _feed_rows(
            account, size - size // 5 - size // 25 - 100 - 50, feed_start, salt=size
        )
        for account, size in zip(checking, (big, mid), strict=True)
    }
    every = [row for rows in feeds.values() for row in rows]
    _identities(every)
    fetch_for = _fetches(session, connection, every, feed_start, fetches_per_day)

    w = _Writer(session)
    for account, size in zip(checking, (big, mid), strict=True):
        _history(
            w,
            account,
            size,
            feed=feeds[account.id],
            fetch_for=fetch_for,
            others=other_accounts,
            payees=payees,
            spending=spending,
            pay=pay,
            uncategorized=uncategorized,
            start=start,
            feed_start=feed_start,
        )
    for i, account in enumerate(other_accounts):
        for g in range(small):
            day = feed_start + timedelta(days=g * FEED_DAYS // small)
            amount = _amount(g + i * 104729)
            w.row(
                day=day,
                status="posted",
                origin="import",
                legs=[(account.id, amount), ((pay if amount > 0 else spending).id, -amount)],
                fetch=fetch_for[day],
                payee=payees[(g + i) % len(payees)],
                description=TEXTS[(g + i) % len(TEXTS)],
                content_hash=f"small-{i}-{g}",
            )
    w.flush()
    balances.mark_dirty(session, start)
    # The zero-sum constraint triggers run at commit, one per row; planned on
    # the statistics of empty tables they scan the whole table each.
    session.execute(text("ANALYZE"))
    session.commit()
    # Posted by a person before the bank posted it: the event comes after
    # the row's creation (clearing.locally_posted_clause).
    for row in every:
        if row.locally_posted:
            session.add(
                Event(
                    type="transaction.posted",
                    entity_type="transaction",
                    entity_id=row.tx_id,
                    payload={"transaction_id": str(row.tx_id)},
                )
            )
    session.commit()
    transfers.sync_candidate_suggestions(session)
    session.execute(text("ANALYZE"))
    session.commit()
    rows = session.scalar(text("SELECT count(*) FROM transactions")) or 0
    return Seeded(big=checking[0], mid=checking[1], others=other_accounts, rows=rows)


def add_splits(client: Any, account: Account, *, every: int = 8, account_line: str) -> int:
    """Split every ``every``-th posted row of the last year on ``account``
    through the API, as people and agents split paychecks and card payments:
    two category lines, or every third split a category line and a line on
    ``account_line`` (an ``[Account]`` line, a split entry). Returns how many
    were made. The scale seed before had no splits, and a page of them reads
    each split's lines and entries (#1434)."""
    from sqlalchemy import select

    from purser import db
    from purser.lineage import chain_head_clause

    since = today() - timedelta(days=365)
    with db.get_sessionmaker()() as session:
        rows = session.execute(
            select(Transaction.stable_id, Posting.amount)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status == "posted",
                Transaction.date >= since,
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                chain_head_clause(),
            )
            .order_by(Transaction.date.desc(), Transaction.id)
        ).all()
    made = 0
    # Each split's commit would recompute a year of every account's running
    # balances: nine tenths of the seeding time. The dirty cursor keeps the
    # earliest date instead, and one recompute at the end stores the same rows.
    with pytest.MonkeyPatch.context() as held:
        held.setattr(balances, "recompute_running", lambda session: None)
        for i, (stable_id, amount) in enumerate(rows[::every]):
            made += _split(client, stable_id, Decimal(amount), account_line if i % 3 == 0 else None)
    with db.get_sessionmaker()() as session:
        balances.recompute_running(session)
        session.commit()
    return made


def _split(client: Any, stable_id: uuid.UUID, amount: Decimal, account_line: str | None) -> bool:
    half = (amount / 2).quantize(Decimal("0.01"))
    second = f"[{account_line}]" if account_line else "expenses.bench_spending"
    response = client.put(
        f"/transactions/{stable_id}/split",
        json={
            "lines": [
                {"category": "expenses.bench_spending", "amount": str(half)},
                {"category": second, "amount": str(amount - half)},
            ]
        },
    )
    return bool(response.status_code == 200)
