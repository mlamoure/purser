"""Lines in the old shape (decision 118: bank rows voided into the split).
Before the last pass they are settled: never waiting, never matched, never
held by the true-up, refused by a merge (review of PR #1049, BLOCKER 1).
The last pass (decision 221) converts every line it can, one straddling a
reconciliation included, and marks the rest Kept, so nothing lists them."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import historical_edits, merges, reconciliation, split_backing, splits
from purser.models import Merge, Transaction
from tests.conftest import today
from tests.test_merges_starting_figure import _token
from tests.test_migration_merges import Ledger, _balances

D = Decimal


def test_legacy_backed_line_is_not_waiting_nor_matched(clean_db: None, db_session: Session) -> None:
    """The review's repro: an unrelated deposit of the same figure (an
    employer match) must not settle a line the old backing already settles."""
    book = Ledger(db_session)
    backer = book.row(book.plan, "100.00", 12)
    book.backed_split("700.00", 20, [(book.plan, "-100.00", [backer])])
    book.row(book.plan, "100.00", 10)
    db_session.flush()
    before = _balances(db_session)
    assert before["assets.plan"] == D("200.00")  # old backer counted once, match once

    assert merges.waiting_entries(db_session, account_ids=[book.plan.id]) == []
    assert merges.held_for_waiting(db_session, book.plan, today()) == (D("0.00"), 0)
    assert split_backing.settle_arrivals(db_session) == 0
    db_session.flush()
    assert _balances(db_session)["assets.plan"] == before["assets.plan"]


def _left_line(
    book: Ledger, reason: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[Transaction, Transaction]:
    """A backed line the last pass (decision 221) cannot convert for
    ``reason`` and marks Kept, and an unrelated row of the same figure that
    could otherwise settle it."""
    session = book.session
    backer = book.row(book.plan, "100.00", 12)
    head = book.backed_split("700.00", 20, [(book.plan, "-100.00", [backer])])
    other = book.row(book.plan, "100.00", 10)
    session.flush()
    if reason == "closed_own_account":
        book.checking.closed_at = book.checking.created_at
    original = splits.detach_rows
    if reason == "error":

        def boom(*args: object, **kwargs: object) -> list[Transaction]:
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(splits, "detach_rows", boom)
    session.flush()
    report = merges.convert_backing(session)
    assert report.converted == 0 and len(report.kept) == 1
    expected = {"closed_own_account": "closed_account", "error": "error: synthetic failure"}[reason]
    assert report.kept[0]["reason"] == expected
    monkeypatch.setattr(splits, "detach_rows", original)
    return head, other


@pytest.mark.parametrize("reason", ["closed_own_account", "error"])
def test_a_line_the_last_pass_cannot_convert_is_kept(
    clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Kept (decision 185's Keep, no ledger change): settled, never waiting
    or matchable, and nothing lists it any more; the next pass leaves it."""
    book = Ledger(db_session)
    head, other = _left_line(book, reason, monkeypatch)
    before = _balances(db_session)

    (entry,) = merges.split_entries(db_session, head)
    assert entry.kept and entry.settled
    cover = merges.coverage(db_session, book.plan)
    assert not merges.is_waiting(entry, cover)
    assert not merges.is_matchable(entry, cover)
    assert merges.open_entries(db_session, account_ids=[book.plan.id]) == []
    assert merges.waiting_entries(db_session, account_ids=[book.plan.id]) == []
    assert merges.held_for_waiting(db_session, book.plan, today()) == (D("0.00"), 0)
    assert split_backing.settle_arrivals(db_session) == 0
    with pytest.raises(merges.MergeError, match="settled the old way"):
        merges.merge(
            db_session,
            entries=[merges.EntryRef(head.id, entry.line)],
            row_ids=[other.id],
            token=None,
        )
    db_session.flush()
    assert _balances(db_session) == before
    assert merges.attention_items(db_session) == []
    assert merges.attention_count(db_session) == 0
    again = merges.convert_backing(db_session)
    assert (again.lines, again.converted, again.kept) == (0, 0, [])


def test_a_line_on_a_closed_destination_is_kept(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    backer = book.row(book.closed, "100.00", 12)
    head = book.backed_split("700.00", 20, [(book.closed, "-100.00", [backer])])
    book.closed.closed_at = book.closed.created_at
    db_session.flush()
    before = _balances(db_session)
    report = merges.convert_backing(db_session)
    assert report.converted == 0
    assert report.kept[0]["reason"] == "closed_account"
    (entry,) = merges.split_entries(db_session, head)
    assert entry.kept and entry.settled
    assert merges.open_entries(db_session, account_ids=[book.closed.id]) == []
    db_session.flush()
    assert _balances(db_session) == before


def test_a_line_straddling_a_reconciliation_converts(clean_db: None, db_session: Session) -> None:
    """Decision 221: nothing about a reconciliation is protected (decision
    215), so a line whose split and bank dates fall either side of a
    reconciled day converts like any other; today's balances do not move."""
    book = Ledger(db_session)
    backer = book.row(book.plan, "100.00", 12)
    head = book.backed_split("700.00", 20, [(book.plan, "-100.00", [backer])])
    db_session.flush()
    day = today() - timedelta(days=15)
    reconciliation.reconcile(
        db_session,
        account_id=book.plan.id,
        as_of=day,
        statement_balance=_balances(db_session, day).get("assets.plan", D("0.00")),
        token=_token(db_session),
    )
    db_session.flush()
    before = _balances(db_session)
    report = merges.convert_backing(db_session)
    assert (report.converted, report.kept) == (1, [])
    # The conversion re-split the split; its line is now a merge's.
    db_session.flush()
    assert not splits.current_backers(db_session, head)
    assert merges.open_entries(db_session, account_ids=[book.plan.id]) == []
    (record,) = db_session.execute(
        select(Merge).where(Merge.account_id == book.plan.id, Merge.unmerged_at.is_(None))
    ).scalars()
    assert record.kind == merges.KIND_FEED_ROWS and record.converted
    assert _balances(db_session) == before


@pytest.mark.parametrize("names_the_row", [False, True])
def test_a_same_lines_re_split_that_leaves_a_kept_lines_row_out_ends_the_keep(
    clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch, names_the_row: bool
) -> None:
    """A compatible resubmission keeps the folded bank row. Explicit removal
    releases it for a new merge after the settlement changes are reviewed."""
    book = Ledger(db_session)
    head, _other = _left_line(book, "error", monkeypatch)
    (backer,) = splits.current_backers(db_session, head)
    before = _balances(db_session)
    lines = [
        splits.LineInput(
            target=line["target"],
            amount=line["amount"],
            memo=line["memo"],
            backing_ids=(backer.id,) if names_the_row and line["kind"] == "account" else (),
        )
        for line in splits.describe_lines(db_session, head)
    ]
    out = splits.split_transaction(db_session, tx_id=head.id, lines=lines, token=_token(db_session))
    db_session.flush()
    now = db_session.get(Transaction, uuid.UUID(out["transaction_id"]))
    assert now is not None
    (entry,) = merges.split_entries(db_session, now)
    assert out["restored_ids"] == []
    assert entry.kept and entry.settled
    assert _balances(db_session) == before
    assert merges.attention_count(db_session) == 0
    token = _token(db_session)
    change = historical_edits.HistoricalEditIn.model_validate(
        {
            "lines": [
                {"category": line.target, "amount": line.amount, "backing_ids": []}
                for line in lines
            ]
        }
    )
    review = historical_edits.preview(db_session, now.id, change, token)
    assert {m["kind"] for m in review["remove_matches"]} == {"merge", "legacy_backing"}
    result = historical_edits.apply(
        db_session,
        now.id,
        change,
        token,
        approved=review["preview_token"],
        retry=uuid.uuid4(),
        remove_matches=True,
    )
    now = db_session.get(Transaction, uuid.UUID(result["transaction_id"]))
    assert now is not None
    (entry,) = merges.split_entries(db_session, now)
    restored_id = str(historical_edits._head(db_session, backer.id).id)
    assert not entry.kept and not entry.settled and not entry.legacy
    assert [e.root for e in merges.waiting_entries(db_session, account_ids=[book.plan.id])] == [
        entry.root
    ]
    # One entry and one row of its amount are a one-to-one match, never a
    # combination (decision 227): the register's list shows both.
    assert merges.attention_count(db_session) == 0
    (listed,) = merges.attention_items(db_session, account_id=book.plan.id, everything=True)
    assert [e["transaction_id"] for e in listed["entries"]] == [str(now.id)]
    assert restored_id in [r["transaction_id"] for r in listed["rows"]]
    assert listed["combinations"] == [] and listed["reconcile_count"] == 0
    # Both count until the person merges them, as for any unbacked line.
    assert _balances(db_session)["assets.plan"] == before["assets.plan"] + D("100.00")
    merges.merge(
        db_session,
        entries=[merges.EntryRef(now.id, entry.line)],
        row_ids=[uuid.UUID(restored_id)],
        token=None,
    )
    db_session.flush()
    assert _balances(db_session) == before
