"""A page's splits read together answer as each read alone (#1434).

``splits.describe_lines_many`` and ``merges.split_entries_many`` read the
merges, backing rows and events of many splits at once, so a register page
of other accounts' splits no longer reads each one's lines one at a time,
two or three times a page. Every split of a synthetic ledger (category
lines, ``[Account]`` lines, one with a line kept, a re-split) reads the same
both ways. Synthetic data only.
"""

from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db, merges, splits
from purser.models import Transaction
from tests.register_scale_seed import add_splits, seed


def test_many_splits_read_together_answer_as_one_at_a_time(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as session:
        seeded = seed(session, big=800, mid=400, others=2, small=40, fetches_per_day=1)
    lines_to = seeded.others[0]
    made = add_splits(admin_client, seeded.big, every=4, account_line=lines_to.path)
    assert made >= 6
    with db.get_sessionmaker()() as session:
        heads = list(
            session.scalars(
                select(Transaction).where(
                    Transaction.split_account_id.is_not(None),
                    Transaction.superseded_by.is_(None),
                    Transaction.is_reversal.is_(False),
                )
            )
        )
        assert len(heads) >= made
        together = splits.describe_lines_many(session, heads)
        entries = merges.split_entries_many(session, heads)
        page = merges.PageReads(session)
        page.prefetch(heads)
        with_lines = 0
        for head in heads:
            assert together[head.id] == splits.describe_lines(session, head)
            alone = merges.split_entries(session, head)
            assert [(e.head.id, e.index, e.account.id, e.amount) for e in entries[head.id]] == [
                (e.head.id, e.index, e.account.id, e.amount) for e in alone
            ]
            assert page.entries(head) == entries[head.id]
            with_lines += bool(alone)
        assert with_lines >= 2
