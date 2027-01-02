"""The stored open sides (#1432) after the app's own writes.

``tests/test_clearing_open.py`` checks each trigger on rows it writes itself.
Here the services and routes do the writing, on a ledger whose settled sides
have left ``clearing_open``: after each write, before and after settling and
after the nightly recheck, the not-cleared set is the one every live side
gives. Synthetic data only.
"""

import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text

from purser import clearing, clearing_open, clock, db
from purser.models import Account, ClearedMark, ClearingOpen, Connection, Transaction
from tests import test_feed, test_matching, test_merges, test_transfers, test_voids
from tests.conftest import today
from tests.test_clearing_open import _every_row
from tests.test_matching import _expected, _imported
from tests.test_splits_feed import PAYROLL

feed_env = test_feed.feed_env
seeded = test_matching.seeded

Sides = dict[clearing.SideKey, Decimal]


def _not_cleared() -> Sides:
    """The not-cleared set, checked against the one read from every row."""
    with db.get_sessionmaker()() as session:
        accounts = list(session.scalars(select(Account).where(Account.connection_id.is_not(None))))
        assert accounts
        today = clock.ledger_today()
        found = clearing.balance_sides(session, accounts, today)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(clearing_open, "rows_on", _every_row)
            assert clearing.balance_sides(session, accounts, today) == found
        return {key: side.amount for key, side in found.items()}


def _open() -> set[clearing.SideKey]:
    with db.get_sessionmaker()() as session:
        return {
            (row_id, account_id)
            for row_id, account_id in session.execute(
                select(ClearingOpen.transaction_id, ClearingOpen.account_id)
            )
        }


def _settled() -> Sides:
    """The set once settled, the same before, after, and after the recheck."""
    found = _not_cleared()
    clearing_open.settle()
    assert _not_cleared() == found
    left = _open()
    clearing_open.settle(recheck=True)
    assert _open() == left
    assert _not_cleared() == found
    return found


def _feed_checking() -> None:
    """Give the account a bank feed, as mapping one would."""
    with db.get_sessionmaker()() as session:
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        account = session.query(Account).filter(Account.path == "assets.checking").one()
        account.connection_id, account.external_id = connection.id, "SYN-CHK"
        session.commit()


def _live(account_path: str) -> set[clearing.SideKey]:
    """The sides of the account's live rows."""
    with db.get_sessionmaker()() as session:
        return {
            (row_id, account_id)
            for row_id, account_id in session.execute(
                text(
                    "SELECT t.id, p.account_id FROM transactions t"
                    " JOIN postings p ON p.transaction_id = t.id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE a.path = CAST(:p AS ltree) AND t.status <> 'void' AND NOT EXISTS"
                    " (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)"
                ),
                {"p": account_path},
            )
        }


CHECKING = test_merges.CHECKING


def _paid_split_then_plan_deleted(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A settled ledger where three rows no bank row backs share one
    public ID on checking, two of -2500 and one of 2500: what deleting an
    account left behind before #1635, so the delete runs here without the
    steps that take such rows along and keep a transaction's line whole."""
    from purser.admin import account_delete

    harness = test_feed.FeedHarness(client, monkeypatch)
    pays = [test_merges._row("pay", 10, "2500.00", PAYROLL)]
    cid, _ = test_merges._pay_split(harness, pays, ["-600.00"])
    plan_rows = [test_merges._row("c", 1, "600.00", "CONTRIBUTION")]
    harness.use_payload(test_merges._payload(pays, plan_rows, "600.00"))
    assert harness.sync(cid)["split_backing_attached"] == 1
    _settled()
    with db.get_sessionmaker()() as session:
        plan = session.query(Account).filter(Account.path == test_merges.PLAN).one()
        nothing = text("SELECT NULL::uuid, NULL::uuid WHERE FALSE")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(account_delete, "_LEFTOVERS", nothing)
            patch.setattr(account_delete, "_RELINKS", nothing)
            account_delete.execute_delete(session, plan, actor_token_id=None)
        session.commit()
    assert sorted(_settled().values()) == [Decimal(-2500), Decimal(-2500), Decimal(2500)]
    assert len(_shared_ids()) == 1


def test_leftover_reversals_read_as_rows_no_bank_row_backs(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a ledger where an earlier deletion left them at the head of their
    chains. A deletion now leaves none (tests/test_admin_delete_account_others.py)."""
    _paid_split_then_plan_deleted(client, monkeypatch)


def _shared_ids() -> set[uuid.UUID]:
    """The public IDs of the rows Not cleared lists."""
    with db.get_sessionmaker()() as session:
        ids = {row_id for row_id, _ in _not_cleared()}
        return set(session.scalars(select(Transaction.stable_id).where(Transaction.id.in_(ids))))


def _pages(client: TestClient) -> tuple[Any, Any]:
    """Checking's balance summary and its Not cleared view."""
    accounts = client.get("/accounts").json()
    (account_id,) = [a["id"] for a in accounts if a["path"] == CHECKING]
    summary = client.get(f"/accounts/{account_id}")
    listed = client.get("/transactions", params={"account": CHECKING, "status": "unmatched"})
    assert (summary.status_code, listed.status_code) == (200, 200)
    return summary.json()["bank_snapshot"]["comparison"], listed.json()["items"]


def _same_pages(client: TestClient) -> tuple[Any, Any]:
    """Both, checked against the ones read from every row."""
    found = _pages(client)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(clearing_open, "rows_on", _every_row)
        assert _pages(client) == found
    return found


def _mark_the_row(client: TestClient) -> None:
    (shared,) = _shared_ids()
    response = client.put(f"/transactions/{shared}/cleared", json={"cleared": True})
    assert response.status_code == 200, response.text


def _reconcile(client: TestClient) -> None:
    accounts = client.get("/accounts").json()
    (account_id,) = [a["id"] for a in accounts if a["path"] == CHECKING]
    response = client.post(
        f"/accounts/{account_id}/reconcile",
        json={"as_of": today().isoformat(), "statement_balance": "2500.00", "dry_run": False},
    )
    assert response.status_code in (200, 201), response.text


MARKINGS = pytest.mark.parametrize("mark", [_mark_the_row, _reconcile])


@MARKINGS
def test_one_mark_on_rows_that_share_an_id_clears_one_of_them(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    mark: Callable[[TestClient], None],
) -> None:
    """The mark is stored once, by public ID. It clears the row that ID
    opens; the other two, both reversals, stay not cleared, before and after
    the background passes (#1629)."""
    _paid_split_then_plan_deleted(client, monkeypatch)
    mark(client)
    with db.get_sessionmaker()() as session:
        assert len(session.scalars(select(ClearedMark)).all()) == 1
    before = _same_pages(client)
    assert sorted(_settled().values()) == [Decimal(-2500), Decimal(-2500)]
    assert _same_pages(client) == before
    summary, listed = before
    assert (summary["not_cleared_count"], listed) == (2, [])  # the register lists no reversal
    assert Decimal(summary["not_cleared_total"]) == -5000


@MARKINGS
def test_the_recheck_puts_back_what_one_mark_took_out_with_it(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    mark: Callable[[TestClient], None],
) -> None:
    """A ledger settled while one mark still took every row of its ID out of
    the table is right again after a night (#1629)."""
    _paid_split_then_plan_deleted(client, monkeypatch)
    mark(client)
    right = _same_pages(client)
    with db.get_sessionmaker()() as session:
        session.execute(text("DELETE FROM clearing_open"))
        session.commit()
    assert _pages(client) != right
    clearing_open.settle()
    assert _pages(client) != right  # only the recheck reads what is not listed
    clearing_open.settle(recheck=True)
    assert _same_pages(client) == right


def test_void_and_restore(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = test_feed.FeedHarness(client, monkeypatch)
    duplicate = test_voids._Duplicate(harness)
    _settled()
    before = _open()
    voided = duplicate.void()
    assert _open() != before
    _settled()
    before = _open()
    response = client.post(f"/transactions/{voided['voided_id']}/restore")
    assert response.status_code == 200, response.text
    assert _open() - before
    _settled()


def test_void_and_restore_of_a_row_no_bank_row_backs(
    seeded: dict[str, str],
    client: TestClient,
) -> None:
    _feed_checking()
    response = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.utilities",
            "amount": "-25.00",
            "date": today().isoformat(),
            "payee": "Example Cafe",
            "status": "posted",
        },
    )
    assert response.status_code == 201, response.text
    row_id = response.json()["id"]
    assert list(_settled().values()) == [Decimal("-25.00")]
    voided = client.post(f"/transactions/{row_id}/void", json={})
    assert voided.status_code == 200, voided.text
    assert _settled() == {}
    restored = client.post(f"/transactions/{row_id}/restore")
    assert restored.status_code == 200, restored.text
    assert list(_settled().values()) == [Decimal("-25.00")]


def _linked_transfer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    """Two bank rows a person linked as one transfer, settled; its id."""
    harness = test_transfers.Harness(client, monkeypatch)
    row = {"posted": test_transfers._epoch(8), "description": "EXAMPLE MOVE"}
    harness.use_payload(
        test_transfers.two_account_payload(
            [{"id": "out", "amount": "-75.00", **row}], [{"id": "in", "amount": "75.00", **row}]
        )
    )
    harness.sync(harness.connect_and_map_both())
    sides = {}
    for path in ("assets.checking", "assets.savings"):
        (sides[path],) = client.get("/transactions", params={"account": path}).json()["items"]
    transfer = sides["assets.checking"]
    if transfer["id"] != sides["assets.savings"]["id"]:
        response = client.post(
            "/matching/confirm-transfer",
            json={"outgoing_id": transfer["id"], "incoming_id": sides["assets.savings"]["id"]},
        )
        assert response.status_code == 200, response.text
        (transfer,) = client.get("/transactions", params={"account": "assets.checking"}).json()[
            "items"
        ]
    assert _settled() == {}
    assert _open() == set()
    return str(transfer["id"])


def test_unlinking_a_transfer(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    transfer = _linked_transfer(client, monkeypatch)
    response = client.post(f"/transactions/{transfer}/unlink-transfer")
    assert response.status_code == 200, response.text
    back = _live("assets.checking") | _live("assets.savings")
    assert len(back) == 2 and back <= _open()
    assert _settled() == {}


def test_purging_one_side_of_a_transfer_gives_the_other_row_back(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser.admin import feed_repair

    _linked_transfer(client, monkeypatch)
    with db.get_sessionmaker()() as session:
        savings = feed_repair.resolve_purge_account(session, "assets.savings")
        feed_repair.execute_purge(session, savings, since=None, actor_token_id=None)
        session.commit()
    assert _live("assets.savings") == set()
    back = _live("assets.checking")
    assert len(back) == 1 and back <= _open()
    assert _settled() == {}


def test_a_match_that_follows_the_bank_row(
    seeded: dict[str, str],
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """The bank posts a matched pending row: the match moves to the posted one
    (``match.carry``)."""
    _feed_checking()
    entry = _expected(client, "-180.00", today())
    pending = _imported(
        client, migrated_engine, "assets.checking", "-180.00", today(), status="pending"
    )
    matched = client.post("/matching/match", json={"expected_id": entry, "posted_id": pending})
    assert matched.status_code == 200, matched.text
    _settled()
    posted = _imported(client, migrated_engine, "assets.checking", "-180.00", today())
    _settled()

    def versions() -> dict[Any, int]:
        with db.get_sessionmaker()() as session:
            return dict(
                session.execute(select(ClearingOpen.transaction_id, ClearingOpen.version)).all()
            )

    before = versions().get(uuid.UUID(posted))
    test_matching.TestFeedVoidedMatch()._void(pending, posted)
    with migrated_engine.connect() as conn:
        moved = conn.execute(text("SELECT expected_id, posted_id FROM matches")).one()
    assert (str(moved[0]), str(moved[1])) == (entry, posted)
    assert versions()[uuid.UUID(posted)] != before
    _settled()
