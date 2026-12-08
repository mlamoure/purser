"""Split entries a bank row could settle together (issue #1186 J and K,
decisions 227 and 228).

Needs attention lists a merge of several split entries only as a
**supported combination**: one unconfirmed bank row and two or more waiting
entries of its account, each dated so the row is inside its row window,
summing exactly to the row. A waiting entry whose row window closed with
nothing that fits is **historical with no counterpart**: the account
reconciliation's, with Keep, never Needs attention's. Purser merges nothing
by itself.

Synthetic data only: a fictional payroll, a checking account and a plan
account on one bank connection. Dates count back from the pinned clock's
today.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import attention, crypto, merges, review, split_backing
from purser.core import ledger as core
from purser.models import Account, Merge, Posting, RawFetch, Transaction
from purser.models import Suggestion as SuggestionRow
from tests.conftest import today
from tests.test_merges_starting_figure import _token
from tests.test_migration_merges import Ledger

D = Decimal


def _split(book: Ledger, days_ago: int, *lines: str) -> Transaction:
    """A paycheck split ``days_ago`` with one plan line per amount."""
    head = book.backed_split("2500.00", days_ago, [(book.plan, line, []) for line in lines])
    book.session.flush()
    return head


def _only(session: Session, book: Ledger) -> dict:
    """The plan's item on the register's list (``GET /merges``)."""
    (item,) = merges.attention_items(session, account_id=book.plan.id, everything=True)
    return item


def _keys(combination: dict) -> list[tuple[str, int]]:
    return [(e["transaction_id"], e["line"]) for e in combination["entries"]]


# --------------------------------------------------------------------------
# A supported combination (decision 227)
# --------------------------------------------------------------------------


def test_two_entries_of_two_splits_and_one_row(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    a = _split(book, 10, "-100.00")
    b = _split(book, 10, "-200.00")
    row = book.row(book.plan, "300.00", 1)
    db_session.flush()

    (item,) = merges.attention_items(db_session)
    (found,) = item["combinations"]
    assert found["row"] == {
        "transaction_id": str(row.id),
        "date": today() - timedelta(days=1),
        "amount": D("300.00"),
        "status": "posted",
        "description": row.description,
    }
    assert sorted(_keys(found)) == sorted([(str(a.id), 2), (str(b.id), 2)])
    assert sorted(e["amount"] for e in found["entries"]) == [D("100.00"), D("200.00")]
    for entry in found["entries"]:
        assert entry["date"] == today() - timedelta(days=10)
        assert entry["days_from_row"] == -9
        assert entry["payee"] == "EXAMPLE PAYROLL"
    assert found["total"] == D("300.00") and found["difference"] == D("0.00")
    assert found["same_payee"] is True
    assert item["reconcile_count"] == 0
    assert [e["no_counterpart"] for e in item["entries"]] == [False, False]
    assert merges.attention_count(db_session) == 1


def test_three_entries_of_one_split(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    head = _split(book, 5, "-100.00", "-50.00", "-25.00")
    row = book.row(book.plan, "175.00", 2)
    db_session.flush()

    (found,) = _only(db_session, book)["combinations"]
    assert found["row"]["transaction_id"] == str(row.id)
    assert _keys(found) == [(str(head.id), 2), (str(head.id), 3), (str(head.id), 4)]
    assert found["total"] == D("175.00") and found["same_payee"] is True


def test_the_combination_merges_as_listed_and_then_leaves(
    clean_db: None, db_session: Session
) -> None:
    """The item's entries and row are exactly what ``merge`` takes: a
    review opened on them merges with no other choice to make."""
    book = Ledger(db_session)
    _split(book, 10, "-100.00")
    _split(book, 10, "-200.00")
    book.row(book.plan, "300.00", 1)
    db_session.flush()
    (found,) = _only(db_session, book)["combinations"]
    refs = [merges.EntryRef(uuid.UUID(e["transaction_id"]), e["line"]) for e in found["entries"]]
    rows = [uuid.UUID(found["row"]["transaction_id"])]
    token = _token(db_session)

    preview = merges.merge(db_session, entries=refs, row_ids=rows, token=token, dry_run=True)
    assert preview["dry_run"] is True and preview["amount"] == found["total"]
    assert db_session.execute(select(Merge)).first() is None
    merges.merge(db_session, entries=refs, row_ids=rows, token=token)
    db_session.flush()
    assert merges.attention_items(db_session, everything=True) == []
    assert merges.attention_count(db_session) == 0


def test_a_cent_off_is_no_combination(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    _split(book, 10, "-100.00")
    _split(book, 10, "-200.00")
    book.row(book.plan, "300.01", 1)
    db_session.flush()

    # Not in Needs attention; the register's list still shows both sides.
    assert merges.attention_items(db_session) == []
    assert merges.attention_count(db_session) == 0
    item = _only(db_session, book)
    assert item["combinations"] == []
    assert len(item["entries"]) == 2 and [r["amount"] for r in item["rows"]] == [D("300.01")]


def test_an_entry_outside_the_row_window_is_no_combination(
    clean_db: None, db_session: Session
) -> None:
    book = Ledger(db_session)
    _split(book, 20, "-100.00")  # the row comes 19 days after it: past the window
    _split(book, 3, "-200.00")
    book.row(book.plan, "300.00", 1)
    db_session.flush()
    assert _only(db_session, book)["combinations"] == []
    assert merges.attention_count(db_session) == 0

    # A pair whose row is inside both windows is one.
    _split(book, 12, "-41.00")
    _split(book, 3, "-61.00")
    book.row(book.plan, "102.00", 1)
    db_session.flush()
    (found,) = _only(db_session, book)["combinations"]
    assert found["total"] == D("102.00")
    assert sorted(e["days_from_row"] for e in found["entries"]) == [-11, -2]


def test_one_entry_that_fits_alone_is_the_one_to_one_cards(
    clean_db: None, db_session: Session
) -> None:
    book = Ledger(db_session)
    alone = _split(book, 10, "-100.00")
    exact = book.row(book.plan, "100.00", 1)
    db_session.flush()
    # One entry, one row of its amount: never a combination.
    assert _only(db_session, book)["combinations"] == []
    assert merges.attention_count(db_session) == 0

    # The card offers that pair; a second entry that would sum with the
    # first to another row is not combined with what the card holds.
    assert split_backing.sync_cards(db_session)["split_backing_cards_created"] == 1
    _split(book, 9, "-200.00")
    book.row(book.plan, "300.00", 1)
    db_session.flush()
    rows, entries = split_backing.offered(db_session)
    assert rows == {exact.id} and {key[0] for key in entries} == {alone.id}
    item = _only(db_session, book)
    assert item["combinations"] == []
    assert len(item["entries"]) == 2 and len(item["rows"]) == 2  # still the register's list
    assert merges.attention_count(db_session) == 0


def test_nothing_merges_a_combination_on_its_own(clean_db: None, db_session: Session) -> None:
    """The import's certain step and the card step both leave it alone."""
    book = Ledger(db_session)
    _split(book, 10, "-100.00")
    _split(book, 10, "-200.00")
    book.row(book.plan, "300.00", 1)
    db_session.flush()

    assert split_backing.settle_arrivals(db_session) == 0
    cards = split_backing.sync_cards(db_session)
    assert cards["split_backing_cards_created"] == 0
    db_session.flush()
    assert db_session.execute(select(Merge)).first() is None
    assert db_session.execute(select(SuggestionRow)).first() is None
    assert len(_only(db_session, book)["combinations"]) == 1


def test_the_count_is_accounts_with_a_combination(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    # The plan: two combinations. The HSA: entries and a row that add up to
    # nothing. One account counts.
    _split(book, 10, "-100.00")
    _split(book, 10, "-200.00")
    book.row(book.plan, "300.00", 2)
    _split(book, 6, "-41.00", "-61.00")
    book.row(book.plan, "102.00", 1)
    book.backed_split("2500.00", 6, [(book.hsa, "-75.00", [])])
    book.row(book.hsa, "80.00", 1)
    db_session.flush()

    (item,) = merges.attention_items(db_session)
    assert item["account_id"] == str(book.plan.id) and len(item["combinations"]) == 2
    assert merges.attention_count(db_session) == 1
    assert merges.attention_count(db_session, account_id=book.hsa.id) == 0
    listed = merges.attention_items(db_session, everything=True)
    assert {i["account_id"] for i in listed} == {str(book.plan.id), str(book.hsa.id)}

    summary = attention.summary(db_session)
    (counted,) = [t for t in summary["types"] if t["key"] == "split_entries"]
    assert (counted["count"], counted["counted"]) == (1, 1)


def test_needs_attention_shows_the_evidence_and_merge(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    a = _split(book, 10, "-100.00")
    b = _split(book, 10, "-200.00")
    row = book.row(book.plan, "300.00", 1)
    db_session.flush()

    picture = attention.picture(db_session, kind="split_entries")
    (group,) = picture["groups"]
    assert (group["count"], group["counted"]) == (1, 1)
    (item,) = group["items"]
    assert item["id"] == str(book.plan.id) and item["account"] == "Plan"
    (found,) = item["combinations"]
    assert found["row"]["transaction_id"] == str(row.id)
    assert D(found["row"]["amount"]) == D("300.00") and found["row"]["status"] == "posted"
    assert sorted(e["transaction_id"] for e in found["entries"]) == sorted([str(a.id), str(b.id)])
    assert {e["days_from_row"] for e in found["entries"]} == {-9}
    assert (D(found["total"]), D(found["difference"]), found["same_payee"]) == (
        D("300.00"),
        D("0.00"),
        True,
    )
    assert "combination_count" not in item
    # One fixed action; the person's choice of combination supplies the rest.
    assert item["actions"] == [
        {
            "label": "Merge",
            "tool": "merge_split_entries",
            "arguments": {"account": str(book.plan.id)},
            "needs": ["entries", "row_ids"],
        }
    ]
    # The widget's read under withhold returns the same evidence.
    (detail,) = attention.details(db_session, [str(book.plan.id)])
    assert detail["combinations"] == item["combinations"]


def test_an_item_lists_three_combinations_and_says_how_many(
    clean_db: None, db_session: Session
) -> None:
    book = Ledger(db_session)
    for n, days_ago in enumerate((40, 30, 20, 10), start=1):
        _split(book, days_ago, f"-{n}00.00", f"-{n}0.00")
        book.row(book.plan, f"{n * 110}.00", days_ago - 1)
    db_session.flush()

    assert len(_only(db_session, book)["combinations"]) == 4
    (group,) = attention.picture(db_session, kind="split_entries")["groups"]
    (item,) = group["items"]
    assert len(item["combinations"]) == attention.COMBINATIONS_SHOWN == 3
    assert item["combination_count"] == 4 and group["count"] == 1


# --------------------------------------------------------------------------
# The choice among subsets, and the bound (no database: transient rows)
# --------------------------------------------------------------------------

ACCOUNT = uuid.UUID(int=1)
DAY = date(2026, 6, 15)


def _bank_row(amount: str, on: date = DAY) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        date=on,
        status="posted",
        postings=[Posting(account_id=ACCOUNT, amount=D(amount), currency="USD")],
    )


def _entries(split: int, on: date, *legs: str, payee: int | None = 1) -> list[merges.Entry]:
    """The lines of one split (id ``split``), one entry per leg."""
    head = Transaction(
        id=uuid.UUID(int=split),
        date=on,
        status="posted",
        payee_id=uuid.UUID(int=payee) if payee else None,
    )
    account = Account(id=ACCOUNT)
    return [
        merges.Entry(head=head, root=head.id, index=i, account=account, amount=-D(leg), memo=None)
        for i, leg in enumerate(legs, start=1)
    ]


def _chosen(entries: list[merges.Entry], row: Transaction) -> list[tuple[int, int]] | None:
    found, _ = merges.supported_combinations(ACCOUNT, entries, [row])
    if not found:
        return None
    (one,) = found
    return [(e.head.id.int, e.index) for e in one.entries]


def test_the_fewest_splits_win() -> None:
    """The two lines of one split, not a line each of two."""
    entries = [
        *_entries(1, DAY, "100.00"),
        *_entries(2, DAY, "200.00"),
        *_entries(3, DAY - timedelta(days=3), "100.00", "200.00"),
    ]
    # The one-split pair wins though the two-split pair is nearer in date.
    assert _chosen(entries, _bank_row("300.00")) == [(3, 1), (3, 2)]


def test_then_the_nearest_dates_win() -> None:
    entries = [
        *_entries(1, DAY - timedelta(days=6), "100.00", "200.00"),
        *_entries(2, DAY - timedelta(days=2), "100.00", "200.00"),
        *_entries(3, DAY + timedelta(days=4), "100.00", "200.00"),
    ]
    assert _chosen(entries, _bank_row("300.00")) == [(2, 1), (2, 2)]


def test_then_the_lowest_keys_win_on_every_read() -> None:
    entries = [
        *_entries(7, DAY, "100.00", "200.00"),
        *_entries(4, DAY, "100.00", "200.00"),
        *_entries(9, DAY, "100.00", "200.00"),
    ]
    row = _bank_row("300.00")
    assert _chosen(entries, row) == [(4, 1), (4, 2)]
    assert _chosen(list(reversed(entries)), row) == [(4, 1), (4, 2)]


def test_every_fitting_entry_has_a_counterpart_chosen_or_not() -> None:
    entries = [
        *_entries(1, DAY, "100.00", "200.00"),
        *_entries(2, DAY - timedelta(days=5), "100.00"),
        *_entries(3, DAY, "55.00"),
    ]
    found, fitting = merges.supported_combinations(ACCOUNT, entries, [_bank_row("300.00")])
    assert [(e.head.id.int, e.index) for e in found[0].entries] == [(1, 1), (1, 2)]
    # Split 2's line fits with split 1's second line; split 3's fits nothing.
    assert {(key[0].int, key[1]) for key in fitting} == {(1, 1), (1, 2), (2, 1)}


def test_only_entries_in_the_rows_direction_and_window() -> None:
    row = _bank_row("300.00")
    # A deposit is not made of a larger deposit and a withdrawal.
    assert _chosen([*_entries(1, DAY, "400.00"), *_entries(2, DAY, "-100.00")], row) is None
    # The row may come up to 14 days after the split and 7 days before it.
    after = merges.ROW_WINDOW_AFTER_DAYS
    before = merges.ROW_WINDOW_BEFORE_DAYS
    inside = [
        *_entries(1, DAY - timedelta(days=after), "100.00"),
        *_entries(2, DAY + timedelta(days=before), "200.00"),
    ]
    assert _chosen(inside, row) == [(1, 1), (2, 1)]
    early = [*_entries(1, DAY - timedelta(days=after + 1), "100.00"), *_entries(2, DAY, "200.00")]
    late = [*_entries(1, DAY, "100.00"), *_entries(2, DAY + timedelta(days=before + 1), "200.00")]
    assert _chosen(early, row) is None and _chosen(late, row) is None
    # Payees: one shared payee, or not.
    (same,), _ = merges.supported_combinations(ACCOUNT, inside, [row])
    assert same.same_payee is True
    mixed = [*_entries(1, DAY, "100.00"), *_entries(2, DAY, "200.00", payee=2)]
    (two,), _ = merges.supported_combinations(ACCOUNT, mixed, [row])
    unnamed = [*_entries(1, DAY, "100.00", "200.00", payee=None)]
    (none,), _ = merges.supported_combinations(ACCOUNT, unnamed, [row])
    assert two.same_payee is False and none.same_payee is False


def test_the_search_is_bounded() -> None:
    """Twelve candidates a row, the nearest first; eight entries at most."""
    assert (merges.COMBINATION_CANDIDATES, merges.COMBINATION_MAX_ENTRIES) == (12, 8)
    near = [e for n in range(1, 12) for e in _entries(n, DAY, "1000.00")]  # eleven, same day
    far = _entries(50, DAY - timedelta(days=5), "3.00")
    row = _bank_row("1003.00")
    # The far entry is the twelfth candidate: found.
    assert _chosen([*near, *far], row) == [(50, 1), (1, 1)]
    # One more near entry makes it the thirteenth: not read.
    assert _chosen([*near, *_entries(12, DAY, "1000.00"), *far], row) is None
    # Eight entries make a combination; nine do not.
    ones = [e for n in range(1, 10) for e in _entries(n, DAY, "1.00")]
    assert len(_chosen(ones, _bank_row("8.00")) or []) == 8
    assert _chosen(ones, _bank_row("9.00")) is None


# --------------------------------------------------------------------------
# Historical with no counterpart (decision 228)
# --------------------------------------------------------------------------


def _flags(session: Session, book: Ledger) -> dict[str, bool]:
    item = _only(session, book)
    flags = {e["transaction_id"]: e["no_counterpart"] for e in item["entries"]}
    assert item["reconcile_count"] == sum(flags.values())
    return flags


def test_a_recent_entry_still_has_its_window(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    on_the_edge = _split(book, merges.ROW_WINDOW_AFTER_DAYS, "-100.00")
    past_it = _split(book, merges.ROW_WINDOW_AFTER_DAYS + 1, "-200.00")
    db_session.flush()
    assert _flags(db_session, book) == {str(on_the_edge.id): False, str(past_it.id): True}
    assert merges.lines_without_counterpart(db_session, on_the_edge) == set()
    assert merges.lines_without_counterpart(db_session, past_it) == {2}


def test_an_old_entry_with_a_row_that_fits_alone(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    head = _split(book, 30, "-100.00")
    book.row(book.plan, "100.00", 20)  # ten days after it, its amount exactly
    db_session.flush()
    assert _flags(db_session, book) == {str(head.id): False}
    # A row of its amount outside its window is no counterpart.
    other = _split(book, 60, "-70.00")
    book.row(book.plan, "70.00", 40)
    db_session.flush()
    assert _flags(db_session, book) == {str(head.id): False, str(other.id): True}


def test_an_old_entry_a_card_offers_rows_for(clean_db: None, db_session: Session) -> None:
    """A feed that sends one row per fund: no row fits alone, and the day's
    set from one fetch is the one-to-one card's."""
    book = Ledger(db_session)
    head = _split(book, 30, "-100.00")
    fetch = RawFetch(
        connection_id=book.connection.id,
        content_hash=uuid.uuid4().hex,
        payload_enc=crypto.encrypt_json({"accounts": []}),
    )
    db_session.add(fetch)
    db_session.flush()
    for amount in ("60.00", "40.00"):
        book.row(book.plan, amount, 20, status="pending").source_fetch_id = fetch.id
    db_session.flush()
    assert _flags(db_session, book) == {str(head.id): True}
    assert split_backing.sync_cards(db_session)["split_backing_cards_created"] == 1
    assert _flags(db_session, book) == {str(head.id): False}


def test_an_old_entry_in_a_combination(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    a = _split(book, 30, "-100.00")
    b = _split(book, 30, "-200.00")
    book.row(book.plan, "300.00", 20)
    db_session.flush()
    assert _flags(db_session, book) == {str(a.id): False, str(b.id): False}
    assert merges.attention_count(db_session) == 1


def test_an_old_entry_with_nothing_is_reconciliations_and_keep_ends_it(
    clean_db: None, db_session: Session
) -> None:
    book = Ledger(db_session)
    head = _split(book, 30, "-100.00")
    recent = _split(book, 2, "-45.00")
    book.row(book.plan, "999.00", 1)  # a row that fits neither
    db_session.flush()

    # Never in Needs attention, however long it waits.
    assert merges.attention_items(db_session) == []
    assert merges.attention_count(db_session) == 0
    assert attention.picture(db_session, kind="split_entries")["groups"] == []
    item = _only(db_session, book)
    assert item["reconcile_count"] == 1
    by_id = {e["transaction_id"]: e for e in item["entries"]}
    assert by_id[str(head.id)]["no_counterpart"] is True
    assert by_id[str(head.id)]["waiting_days"] == 30
    assert by_id[str(recent.id)]["no_counterpart"] is False

    # Keep is unchanged in the ledger and takes it off the list.
    before = merges.held_for_waiting(db_session, book.plan, today())
    kept = merges.keep(db_session, entries=[merges.EntryRef(head.id, 2)], token=_token(db_session))
    db_session.flush()
    assert kept["kind"] == merges.KIND_KEPT
    item = _only(db_session, book)
    assert [e["transaction_id"] for e in item["entries"]] == [str(recent.id)]
    assert item["reconcile_count"] == 0
    assert merges.lines_without_counterpart(db_session, head) == set()
    assert merges.held_for_waiting(db_session, book.plan, today()) == (
        before[0] - D("100.00"),
        before[1] - 1,
    )


# --------------------------------------------------------------------------
# A pending row an API token wrote is a pending row (decision 226)
# --------------------------------------------------------------------------


def test_a_tokens_pending_row_is_no_needs_attention_item(
    clean_db: None, db_session: Session
) -> None:
    from purser import ledger

    book = Ledger(db_session)
    ledger.create_flat_transaction(
        db_session,
        account_ref=str(book.checking.id),
        category_ref=str(book.salary.id),
        amount=D("-12.50"),
        date=today(),
        payee_name="Example Bistro",
        requested_status=core.Status.PENDING,
        origin=core.Origin.AGENT,
        token=None,
    )
    db_session.flush()

    assert "agent_proposals" not in {t.key for t in attention.TYPES}
    summary = attention.summary(db_session)
    assert summary["counted"] == 0
    assert all(t["count"] == 0 for t in summary["types"])
    picture = attention.picture(db_session)
    assert picture["total"] == 0 and picture["groups"] == []
    with pytest.raises(attention.LedgerError, match="uncategorized, reconciliation_adjustments;"):
        attention.picture(db_session, kind="review")
    # The legacy count stays, for transition.
    counts = review.summary(db_session)
    assert counts["agent_pending"] == 1
    (account,) = [a for a in counts["accounts"] if a["account_id"] == book.checking.id]
    assert account["agent_pending"] == 1
