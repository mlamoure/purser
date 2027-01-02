# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Clearing on an account no bank feeds (issue #1665, decision 461).

The person is the evidence there: a transaction of a checking, savings, cash
or credit-card account without a feed is not cleared until they mark it, in
Reconcile or on its row. What a file posted counts as cleared. Nothing waits
for a bank row.

Synthetic data only, dated from the pinned clock.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import clearing, clearing_open, clock, db, ledger, reconciliation
from purser.core import ledger as core
from purser.feed import service as feed_service
from purser.models import (
    Account,
    AuditLog,
    ClearedMark,
    ClearingOpen,
    Connection,
    Transaction,
)
from tests import test_mcp
from tests.conftest import today
from tests.test_bank_snapshot import (
    PATH,
    _archive,
    _bank,
    _feed_transaction,
    _token,
    connected,  # noqa: F401 (fixture re-export)
)
from tests.test_clearing_marks import (
    GROCERIES,
    WALLET,
    _actions,
    _mark,
    _not_cleared,
    _ok,
    _row,
)
from tests.test_clearing_open import _every_row
from tests.test_reconcile_included import _list, _public, _reconcile, _register
from tests.test_reconciliation import _amounts, _commit_token

live_server = test_mcp.live_server
Connected = tuple[uuid.UUID, uuid.UUID]
JAR = "assets.jar"


def _account(client: TestClient, path: str, type_: str = "cash") -> uuid.UUID:
    made = _ok(client.post("/accounts", json={"name": path, "type": type_, "path": path}))
    return uuid.UUID(made["id"])


@pytest.fixture
def wallet(connected: Connected, admin_client: TestClient) -> uuid.UUID:
    return _account(admin_client, WALLET)


def _figures(client: TestClient, account_id: uuid.UUID) -> dict[str, Any]:
    snapshot = _ok(client.get(f"/accounts/{account_id}"))["bank_snapshot"]
    assert (snapshot["status"], snapshot["comparison"]) == ("not_connected", None)
    return dict(snapshot["register_balance"])


def _transfer(client: TestClient, source: str, to: str, amount: str, status: str) -> str:
    body = {"from_account": source, "to_account": to, "amount": amount, "status": status}
    on = (today() - timedelta(days=1)).isoformat()
    return str(_ok(client.post("/transactions/transfer", json={**body, "date": on}))["id"])


def _qif(client: TestClient, rows: list[tuple[str, str, int]], account: str = WALLET) -> Any:
    """Import (amount, cleared mark, days ago) rows onto the account."""
    text = "!Account\nNFile Wallet\nTCash\n^\n!Type:Cash\n"
    for amount, mark, days in rows:
        on = today() - timedelta(days=days)
        text += f"D{on:%m/%d/%Y}\nT{amount}\n{f'C{mark}' if mark else ''}\n".replace("\n\n", "\n")
        text += f"PShop {amount}\n^\n"
    body = {"content": text, "account_map": {"File Wallet": account}}
    return _ok(client.post("/import/qif", json=body))


def _by_amount(client: TestClient, amount: str, account: str = WALLET) -> dict[str, Any]:
    page = _ok(
        client.get(
            "/transactions",
            params={"account": account, "status": ["expected", "pending", "posted"]},
        )
    )
    (row,) = [i for i in page["items"] if Decimal(i["amount"]) == Decimal(amount)]
    return dict(row)


def _open(account_id: uuid.UUID) -> set[uuid.UUID]:
    """The public ids of the rows ``clearing_open`` holds for the account."""
    with db.get_sessionmaker()() as session:
        return set(
            session.scalars(
                select(Transaction.stable_id)
                .join(ClearingOpen, ClearingOpen.transaction_id == Transaction.id)
                .where(ClearingOpen.account_id == account_id)
            )
        )


def _settled(account_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> set[uuid.UUID]:
    """What is not cleared, the same read from the open sides, from every
    side, after settling and after the nightly recheck."""

    def read() -> set[uuid.UUID]:
        with db.get_sessionmaker()() as session:
            account = session.get_one(Account, account_id)
            sides = clearing.balance_sides(session, [account], clock.ledger_today())
            with monkeypatch.context() as patch:
                patch.setattr(clearing_open, "rows_on", _every_row)
                assert clearing.balance_sides(session, [account], clock.ledger_today()) == sides
            rows = clearing._rows(session, {row_id for row_id, _ in sides})
            return {row.stable_id for row in rows.values()}

    found = read()
    clearing_open.settle()
    assert read() == found
    assert _open(account_id) == found  # nothing settled is left in the table
    clearing_open.settle(recheck=True)
    assert _open(account_id) == found
    assert read() == found
    return found


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["pending", "posted"])
def test_a_transaction_is_not_cleared_until_a_person_marks_it(
    wallet: uuid.UUID,
    admin_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    row = _row(admin_client, "-5.00", status, account=WALLET, days=-1)
    shown = _register(admin_client, row, WALLET)
    assert (shown["clearing_status"], shown["clearing_marked"]) == ("not_cleared", False)
    # It waits for no bank.
    assert (shown["unmatched"], shown["waiting_for_bank"]) == (None, False)
    figures = _figures(admin_client, wallet)
    assert (figures["not_cleared_count"], figures["pending_at_bank_count"]) == (1, 0)
    assert Decimal(figures["not_cleared_total"]) == Decimal("-5.00")
    assert Decimal(figures["cleared_balance"]) == 0
    assert _not_cleared(admin_client, WALLET) == {row}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(row)}

    marked = _ok(_mark(admin_client, row))
    assert (marked["status"], marked["clearing_status"]) == (status, "cleared")
    assert (marked["clearing_marked"], marked["clearing_date"]) == (True, today().isoformat())
    figures = _figures(admin_client, wallet)
    assert figures["not_cleared_count"] == 0
    assert Decimal(figures["cleared_balance"]) == Decimal(figures["purser_balance"]) == -5
    assert _settled(wallet, monkeypatch) == set()

    # Taking the mark away lists it again.
    _ok(_mark(admin_client, row, cleared=False))
    assert _not_cleared(admin_client, WALLET) == {row}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(row)}


def test_the_view_of_every_account_and_the_cleared_sort_have_it(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    on_wallet = _row(admin_client, "-5.00", "posted", account=WALLET, days=-2)
    on_feed = _row(admin_client, "-6.00", "pending", days=-3)
    marked = _row(admin_client, "-7.00", "posted", account=WALLET, days=-1)
    _ok(_mark(admin_client, marked))
    everywhere = _ok(admin_client.get("/transactions", params={"status": "unmatched"}))
    assert {i["id"] for i in everywhere["items"]} == {on_wallet, on_feed}
    for scope in ({}, {"account": WALLET}):
        ordered = _ok(
            admin_client.get(
                "/transactions", params={"sort": "cleared", "direction": "asc", **scope}
            )
        )["items"]
        states = [i["clearing_status"] for i in ordered if i["id"] in {on_wallet, marked}]
        assert sorted(states) == ["cleared", "not_cleared"]
        assert states[0] != states[-1]


def test_an_opening_balance_and_an_adjustment_have_no_mark(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = f"!Account\nNFile Wallet\nTCash\n^\n!Type:Cash\nD{today():%m/%d/%Y}\nT40.00\nCX\n"
    body = {
        "content": text + "POpening Balance\nL[File Wallet]\n^\n",
        "account_map": {"File Wallet": WALLET},
    }
    _ok(admin_client.post("/import/qif", json=body))
    done = _ok(_reconcile(admin_client, wallet, "50.00", []))
    assert Decimal(done["adjustment"]) == Decimal("10.00")
    assert done["adjustment_tx_id"] is not None
    items = _ok(admin_client.get("/transactions", params={"account": WALLET}))["items"]
    assert [i["clearing_status"] for i in items] == [None, None]
    assert _list(admin_client, wallet)["items"] == []
    assert _settled(wallet, monkeypatch) == set()


def test_each_side_of_a_transfer_is_cleared_on_its_own(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    jar = _account(admin_client, JAR)
    transfer = _transfer(admin_client, WALLET, JAR, "20.00", "pending")
    planned = _transfer(admin_client, WALLET, JAR, "30.00", "expected")
    assert _not_cleared(admin_client, WALLET) == _not_cleared(admin_client, JAR)
    done = _ok(_reconcile(admin_client, wallet, "-50.00", [transfer, planned]))
    assert (Decimal(done["adjustment"]), done["rows_cleared"]) == (0, 2)
    assert _not_cleared(admin_client, WALLET) == set()
    assert _not_cleared(admin_client, JAR) == {transfer, planned}
    # Entered, so both accounts count it.
    assert _ok(admin_client.get(f"/transactions/{planned}"))["status"] == "pending"
    assert Decimal(_figures(admin_client, jar)["purser_balance"]) == 50


def test_a_transfer_from_a_fed_account_clears_there_by_its_bank(
    wallet: uuid.UUID, connected: Connected, admin_client: TestClient
) -> None:
    transfer = _transfer(admin_client, PATH, WALLET, "60.00", "pending")
    assert _register(admin_client, transfer, PATH)["unmatched"] == "transfer_side"
    assert _register(admin_client, transfer, WALLET)["unmatched"] is None
    _ok(_mark(admin_client, transfer, account=WALLET))
    assert transfer in _not_cleared(admin_client, PATH)
    assert transfer not in _not_cleared(admin_client, WALLET)


@pytest.mark.parametrize("type_", ["loan", "property", "brokerage"])
def test_other_account_types_have_no_marks(
    connected: Connected, admin_client: TestClient, type_: str
) -> None:
    path = f"assets.{type_}"
    account = _account(admin_client, path, type_)
    row = _row(admin_client, "-5.00", "posted", account=path, days=-1)
    assert _register(admin_client, row, path)["clearing_status"] is None
    assert _list(admin_client, account)["items"] == []
    assert _open(account) == set()
    refused = _mark(admin_client, row)
    assert refused.status_code == 422
    assert "a loan, a property or an investment account" in refused.json()["detail"]


# ---------------------------------------------------------------------------
# What a file says
# ---------------------------------------------------------------------------


def test_file_history_counts_as_cleared_and_what_the_file_left_uncleared_is_listed(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file's uncleared row is Quicken's uncashed check: outside the
    balance until a person says the bank's has it."""
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "", 4), ("-9.00", "c", 3)])
    assert _by_amount(admin_client, "-7.00")["clearing_status"] is None
    check = _by_amount(admin_client, "-8.00")
    assert (check["status"], check["clearing_status"]) == ("expected", "not_cleared")
    listed = _list(admin_client, wallet)
    assert Decimal(listed["cleared_balance"]) == Decimal("-16.00")
    (item,) = listed["items"]
    assert (item["transaction_id"], item["kind"]) == (check["id"], "transaction")
    assert Decimal(item["amount"]) == Decimal("-8.00")
    figures = _figures(admin_client, wallet)
    assert (figures["not_cleared_count"], Decimal(figures["not_cleared_total"])) == (1, 0)
    assert _not_cleared(admin_client, WALLET) == {check["id"]}
    views = ["pending", "posted", "unmatched"]
    activity = _ok(admin_client.get("/transactions", params={"account": WALLET, "status": views}))
    assert check["id"] in {i["id"] for i in activity["items"]}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(check["id"])}

    dry = _ok(_reconcile(admin_client, wallet, "-24.00", [check["id"]], dry_run=True))
    assert Decimal(dry["adjustment"]) == 0
    done = _ok(_reconcile(admin_client, wallet, "-24.00", [check["id"]]))
    assert (Decimal(done["adjustment"]), done["rows_cleared"]) == (0, 1)
    ticked = _by_amount(admin_client, "-8.00")
    assert (ticked["status"], ticked["clearing_status"]) == ("posted", "cleared")
    assert ticked["clearing_marked"] is True
    assert _settled(wallet, monkeypatch) == set()
    # A mistaken tick is taken back: it is posted, and listed again.
    _ok(_mark(admin_client, check["id"], cleared=False))
    assert _by_amount(admin_client, "-8.00")["clearing_status"] == "not_cleared"
    assert _settled(wallet, monkeypatch) == {uuid.UUID(check["id"])}


def test_the_ring_posts_a_file_row_and_mark_paid_does_not_clear_it(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "", 4), ("-9.00", "", 3)])
    ring, paid = (_by_amount(admin_client, amount)["id"] for amount in ("-8.00", "-9.00"))
    marked = _ok(_mark(admin_client, ring))
    assert (marked["status"], marked["clearing_status"]) == ("posted", "cleared")
    _ok(admin_client.post(f"/expected/{paid}/settle", json={}))
    assert _by_amount(admin_client, "-9.00")["clearing_status"] == "not_cleared"
    # A correction changes nothing about it.
    _ok(admin_client.patch(f"/transactions/{paid}", json={"category": GROCERIES}))
    assert _not_cleared(admin_client, WALLET) == {paid}


def test_a_file_vouches_only_for_the_sides_it_had(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person made the file's row a transfer: the other account never saw
    the file."""
    jar = _account(admin_client, JAR)
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "X", 4)])
    row = _by_amount(admin_client, "-7.00")["id"]
    _ok(admin_client.patch(f"/transactions/{row}", json={"category": f"[{JAR}]"}))
    split = _by_amount(admin_client, "-8.00")["id"]
    lines = [
        {"category": GROCERIES, "amount": "-5.00"},
        {"category": f"[{JAR}]", "amount": "-3.00"},
    ]
    _ok(admin_client.put(f"/transactions/{split}/split", json={"lines": lines}))
    assert _not_cleared(admin_client, WALLET) == set()
    assert _not_cleared(admin_client, JAR) == {row, split}
    assert _settled(wallet, monkeypatch) == set()
    assert _settled(jar, monkeypatch) == {uuid.UUID(row), uuid.UUID(split)}


def test_a_later_file_that_marks_the_row_cleared_clears_it(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "", 4)])
    assert len(_not_cleared(admin_client, WALLET)) == 1
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "c", 4)])
    row = _by_amount(admin_client, "-8.00")
    assert (row["status"], row["clearing_status"]) == ("posted", "cleared")
    assert _settled(wallet, monkeypatch) == set()


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


def test_reconcile_lists_what_came_since_the_last_one(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    cashed = _row(admin_client, "-30.00", "pending", account=WALLET, days=-20)
    check = _row(admin_client, "-12.00", "pending", account=WALLET, days=-19)
    account = _ok(admin_client.get(f"/accounts/{wallet}"))
    assert account["last_reconciled_on"] is None  # the client starts all ticked
    first = _list(admin_client, wallet, today() - timedelta(days=15))
    assert {i["transaction_id"] for i in first["items"]} == {cashed, check}
    assert first["online_balance"] is None
    done = _ok(
        _reconcile(admin_client, wallet, "-30.00", [cashed], as_of=today() - timedelta(days=15))
    )
    assert (Decimal(done["adjustment"]), done["rows_cleared"]) == (0, 1)
    account = _ok(admin_client.get(f"/accounts/{wallet}"))
    assert account["last_reconciled_on"] == (today() - timedelta(days=15)).isoformat()

    later = _row(admin_client, "-5.00", "pending", account=WALLET, days=-2)
    # The check left unticked is still listed, though dated before it.
    now = _list(admin_client, wallet)
    assert {i["transaction_id"] for i in now["items"]} == {check, later}
    assert Decimal(now["cleared_balance"]) == Decimal("-30.00")
    assert now["as_of"] == today().isoformat()


@pytest.mark.parametrize("basis", ["posted", "pending_inclusive"])
def test_a_reconcile_that_names_nothing_covers_the_whole_balance(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch, basis: str
) -> None:
    """The web app records a manual transaction as pending. A statement of
    such an account knows no pending entries."""
    _row(admin_client, "-5.00", "pending", account=WALLET, days=-9)
    _row(admin_client, "-6.00", "posted", account=WALLET, days=-8)
    after = _row(admin_client, "-7.00", "pending", account=WALLET, days=-1)
    as_of = today() - timedelta(days=4)
    dry = _ok(
        _reconcile(admin_client, wallet, "-11.00", None, as_of=as_of, basis=basis, dry_run=True)
    )
    assert (Decimal(dry["ledger_balance"]), Decimal(dry["adjustment"])) == (-11, 0)
    assert (dry["rows_cleared"], dry["basis"]) == (2, basis)
    done = _ok(_reconcile(admin_client, wallet, "-11.00", None, as_of=as_of, basis=basis))
    assert done["rows_cleared"] == 2
    assert Decimal(done["balance_today"]) == Decimal("-18.00")
    # What it marked has left the open sides at once, not at night.
    assert _open(wallet) == {uuid.UUID(after)}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(after)}


class TestProperties:
    @settings(
        max_examples=30,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(
        type_=st.sampled_from(["checking", "savings", "cash", "credit_card"]),
        rows=st.lists(
            st.tuples(
                st.integers(0, 12),
                _amounts,
                st.sampled_from(["pending", "posted", "file", "file_uncleared"]),
                st.booleans(),
            ),
            max_size=7,
        ),
        days_back=st.integers(0, 12),
        statement=st.decimals(
            min_value=Decimal(-2000), max_value=Decimal(2000), allow_nan=False, places=2
        ),
    )
    def test_the_figure_is_reached_and_only_the_named_are_cleared(
        self,
        db_session: Session,
        type_: str,
        rows: list[tuple[int, Decimal, str, bool]],
        days_back: int,
        statement: Decimal,
    ) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        account = ledger.create_account(
            db_session,
            name=f"Own {suffix}",
            type_=type_,
            path=f"assets.own_{suffix}",
            actor_token_id=token.id,
        )
        category = ledger.ensure_category_path(
            db_session, f"expenses.seed_{suffix}", actor_token_id=token.id
        )
        as_of = today() - timedelta(days=days_back)
        cleared = total = entered = Decimal(0)
        chosen: set[uuid.UUID] = set()
        for back, amount, kind, tick in rows:
            on = today() - timedelta(days=back)
            from_file = kind.startswith("file")
            status = {"pending": "pending", "file_uncleared": "expected"}.get(kind, "posted")
            tx = ledger.create_flat_transaction(
                db_session,
                account_ref=str(account.id),
                category_ref=str(category.id),
                amount=amount,
                date=on,
                payee_name="Synthetic Payee",
                requested_status=core.Status(status),
                origin=core.Origin.IMPORT if from_file else core.Origin.HUMAN,
                token=None if from_file else token,
                content_hash=uuid.uuid4().hex if from_file else None,
            )
            if on > as_of:
                continue
            if kind == "file":
                cleared += amount
            elif tick:
                chosen.add(tx.id)
                total += amount
                entered += amount if kind == "file_uncleared" else 0

        def listed() -> set[uuid.UUID]:
            return set(clearing.open_items(db_session, account, today(), today()))

        def balance() -> Decimal:
            return reconciliation.ledger_balance(
                db_session, account.id, today(), "pending_inclusive"
            )

        kwargs: dict[str, Any] = {
            "account_id": account.id,
            "as_of": as_of,
            "statement_balance": statement,
            "token": token,
            "included_ids": list(chosen),
        }
        before, held = listed(), balance()
        dry = reconciliation.reconcile(db_session, dry_run=True, **kwargs)
        assert (listed(), balance()) == (before, held)
        done = reconciliation.reconcile(db_session, **kwargs)
        for name in ("ledger_balance", "adjustment", "balance_today", "cleared"):
            assert getattr(dry, name) == getattr(done, name)
        target = reconciliation.to_ledger_sign(type_, statement)
        assert done.included is not None
        assert (done.included.cleared_balance, done.included.total) == (cleared, total)
        assert done.adjustment == target - cleared - total
        assert listed() == before - chosen
        assert balance() == held + entered + done.adjustment
        again = reconciliation.reconcile(db_session, **{**kwargs, "included_ids": []})
        assert (again.adjustment, again.cleared) == (0, ())


# ---------------------------------------------------------------------------
# Gaining and losing a feed
# ---------------------------------------------------------------------------


def _snapshot_status(client: TestClient, account_id: uuid.UUID) -> str:
    return str(_ok(client.get(f"/accounts/{account_id}"))["bank_snapshot"]["status"])


@pytest.mark.parametrize("how", ["remove", "disconnect"])
def test_an_account_that_loses_its_feed_keeps_what_was_cleared(
    connected: Connected, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    account_id, connection_id = connected
    raw = _archive(connection_id, [_bank(balance="0")])
    with db.get_sessionmaker().begin() as session:
        session.get_one(Account, account_id).feed_start = today() - timedelta(days=5)
    before_feed = _row(admin_client, "-10.00", "posted", days=-9)
    waited = _row(admin_client, "-11.00", "pending", days=-8)  # Not cleared lists it already
    bank = _public(_feed_transaction("-12.00", core.Status.POSTED, raw))
    at_bank = _public(_feed_transaction("-13.00", core.Status.PENDING, raw))
    manual = _row(admin_client, "-14.00", "pending", days=-1)
    marked = _row(admin_client, "-15.00", "pending", days=-1)
    _ok(_mark(admin_client, marked))
    assert _register(admin_client, before_feed, PATH)["clearing_status"] is None

    if how == "remove":
        with db.get_sessionmaker().begin() as session:
            feed_service.remove_connection(
                session,
                session.get_one(Connection, connection_id),
                actor_token_id=None,
                reason="connection_removed",
                facts={},
            )
    else:
        with db.get_sessionmaker().begin() as session:
            feed_service.disconnect_account(session, account_id, actor_token_id=None)
    assert _snapshot_status(admin_client, account_id) == "not_connected"
    (unmapped,) = _actions("account.unmap")
    assert unmapped.before_after["after"]["marked_cleared"] == [before_feed]

    assert _register(admin_client, before_feed, PATH)["clearing_marked"] is True
    assert _register(admin_client, bank, PATH)["clearing_status"] == "cleared"
    assert _register(admin_client, marked, PATH)["clearing_status"] == "cleared"
    # What the bank only had as pending can never post: a person clears it.
    still_open = {waited, at_bank, manual}
    assert _not_cleared(admin_client) == still_open
    assert _settled(account_id, monkeypatch) == {uuid.UUID(i) for i in still_open}
    kinds = {i["transaction_id"]: i["kind"] for i in _list(admin_client, account_id)["items"]}
    assert kinds[at_bank] == "transaction"
    _ok(_mark(admin_client, at_bank))
    assert at_bank not in _not_cleared(admin_client)


def test_an_account_closed_and_reopened_keeps_what_was_cleared(
    connected: Connected, admin_client: TestClient
) -> None:
    """Closing ends the feed too."""
    account_id, _ = connected
    with db.get_sessionmaker().begin() as session:
        session.get_one(Account, account_id).feed_start = today() - timedelta(days=5)
    before_feed = _row(admin_client, "-10.00", "posted", days=-9)
    back = _row(admin_client, "10.00", "posted", days=-1)
    _ok(admin_client.post(f"/accounts/{account_id}/close", json={}))
    assert _register(admin_client, before_feed, PATH)["clearing_status"] is None
    _ok(admin_client.post(f"/accounts/{account_id}/reopen"))
    assert _not_cleared(admin_client) == {back}
    assert _register(admin_client, before_feed, PATH)["clearing_marked"] is True


def test_an_account_that_gains_a_feed_keeps_its_marks(
    wallet: uuid.UUID, connected: Connected, admin_client: TestClient
) -> None:
    _, connection_id = connected
    old = _row(admin_client, "-5.00", "posted", account=WALLET, days=-9)
    marked = _row(admin_client, "-6.00", "pending", account=WALLET, days=-1)
    manual = _row(admin_client, "-7.00", "pending", account=WALLET, days=-1)
    _ok(_mark(admin_client, marked))
    with db.get_sessionmaker().begin() as session:
        account = session.get_one(Account, wallet)
        account.connection_id, account.external_id = connection_id, "BANK-WALLET"
        account.feed_start = today() - timedelta(days=5)
    assert _register(admin_client, marked, WALLET)["clearing_status"] == "cleared"
    row = _register(admin_client, manual, WALLET)
    assert (row["clearing_status"], row["unmatched"]) == ("not_cleared", "hand_entry")
    # Dated before the feed: history, as on any account with one.
    assert _register(admin_client, old, WALLET)["clearing_status"] is None
    assert _not_cleared(admin_client, WALLET) == {manual}


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


def test_an_agent_marks_and_reconciles_such_an_account(
    wallet: uuid.UUID, admin_client: TestClient, live_server: test_mcp.LiveServer
) -> None:
    one = _row(admin_client, "-5.00", "pending", account=WALLET, days=-2)
    two = _row(admin_client, "-6.00", "pending", account=WALLET, days=-1)
    args = {"account": WALLET, "as_of": today().isoformat(), "statement_balance": "-11.00"}
    listed, marked, done = test_mcp._mcp_call(
        live_server.url,
        _token(admin_client, ["read", "write"]),
        [
            ("search_transactions", {"account": WALLET, "status": ["unmatched", "pending"]}),
            ("mark_cleared", {"transaction_id": one}),
            ("reconcile_account", {**args, "included_ids": [two]}),
        ],
    )
    assert {i["id"]: i["clearing_status"] for i in listed["items"]} == {
        one: "not_cleared",
        two: "not_cleared",
    }
    assert marked["clearing_status"] == "cleared"
    assert Decimal(done["cleared_balance"]) == Decimal("-5.00")
    assert (Decimal(done["adjustment"]), done["included_count"]) == (0, 1)
    with db.get_sessionmaker()() as session:
        marks = session.scalars(select(ClearedMark.stable_id)).all()
        assert {str(i) for i in marks} == {one, two}
        assert session.scalars(select(AuditLog).where(AuditLog.action == "account.reconcile")).one()


# ---------------------------------------------------------------------------
# Linking, matching and taking apart
# ---------------------------------------------------------------------------


def _join(client: TestClient, outgoing: str, incoming: str, **flags: Any) -> str:
    body = {"outgoing_id": outgoing, "incoming_id": incoming, **flags}
    return _public(
        _ok(client.post("/matching/confirm-transfer", json=body))["merged_transaction_id"]
    )


def _unlink(client: TestClient, transfer: str) -> None:
    _ok(client.post(f"/transactions/{transfer}/unlink-transfer"))


def _marks() -> set[tuple[str, str]]:
    with db.get_sessionmaker()() as session:
        rows = session.execute(
            select(ClearedMark.stable_id, Account.path).join(
                Account, Account.id == ClearedMark.account_id
            )
        )
        return {(str(stable_id), str(path)) for stable_id, path in rows}


def test_linking_two_reconciled_rows_keeps_both_accounts_cleared(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    jar = _account(admin_client, JAR)
    out = _row(admin_client, "-60.00", "posted", account=WALLET, days=-20)
    into = _row(admin_client, "60.00", "posted", account=JAR, days=-20)
    _ok(_reconcile(admin_client, wallet, "-60.00", [out]))
    _ok(_reconcile(admin_client, jar, "60.00", [into]))

    merged = _join(admin_client, out, into)
    assert _not_cleared(admin_client, WALLET) == _not_cleared(admin_client, JAR) == set()
    assert _settled(wallet, monkeypatch) == _settled(jar, monkeypatch) == set()
    again = _ok(_reconcile(admin_client, jar, "60.00", [], dry_run=True))
    assert Decimal(again["adjustment"]) == 0
    carried = [
        a.before_after["after"]
        for a in _actions("transaction.mark_cleared")
        if "carried_from" in a.before_after["after"]
    ]
    assert carried == [{"account_id": str(jar), "cleared": True, "carried_from": into}]

    _unlink(admin_client, merged)
    assert _marks() == {(out, WALLET), (into, JAR)}
    assert _settled(wallet, monkeypatch) == _settled(jar, monkeypatch) == set()


@pytest.mark.parametrize("side", [WALLET, JAR])
def test_unlinking_gives_each_side_what_it_had_or_got_since(
    wallet: uuid.UUID, admin_client: TestClient, side: str
) -> None:
    _account(admin_client, JAR)
    out = _row(admin_client, "-60.00", "posted", account=WALLET, days=-2)
    into = _row(admin_client, "60.00", "posted", account=JAR, days=-2)
    had = {WALLET: out, JAR: into}
    _ok(_mark(admin_client, had[side]))
    merged = _join(admin_client, out, into)
    other = JAR if side == WALLET else WALLET
    assert (_not_cleared(admin_client, side), _not_cleared(admin_client, other)) == (
        set(),
        {merged},
    )
    _unlink(admin_client, merged)
    assert _marks() == {(had[side], side)}

    # Changed while they were one transaction: the change goes with its side.
    merged = _join(admin_client, out, into)
    _ok(_mark(admin_client, merged, account=side, cleared=False))
    _ok(_mark(admin_client, merged, account=other))
    _unlink(admin_client, merged)
    assert _marks() == {(had[other], other)}


def test_a_link_to_a_bank_row_keeps_the_mark_of_the_side_without_a_feed(
    wallet: uuid.UUID, connected: Connected, admin_client: TestClient
) -> None:
    raw = _archive(connected[1], [_bank(balance="0")])
    out = _public(_feed_transaction("-60.00", core.Status.POSTED, raw))
    into = _row(admin_client, "60.00", "pending", account=WALLET, days=-1)
    _ok(_reconcile(admin_client, wallet, "60.00", [into]))
    merged = _join(admin_client, out, into)
    assert _not_cleared(admin_client, WALLET) == set()
    assert _register(admin_client, merged, PATH)["clearing_status"] == "cleared"


def test_a_row_taken_into_a_transfer_keeps_its_mark(
    wallet: uuid.UUID, connected: Connected, admin_client: TestClient
) -> None:
    raw = _archive(connected[1], [_bank(balance="0")])
    out = _public(_feed_transaction("-60.00", core.Status.POSTED, raw))
    transfer = _ok(admin_client.patch(f"/transactions/{out}", json={"category": f"[{WALLET}]"}))
    into = _row(admin_client, "60.00", "posted", account=WALLET, days=0)
    _ok(_mark(admin_client, into))
    _ok(admin_client.patch(f"/transactions/{into}", json={"category": f"[{PATH}]"}))
    assert _actions("transfer.absorb")
    assert _not_cleared(admin_client, WALLET) == set()
    _unlink(admin_client, transfer["id"])
    # The transfer stays, and the row it had taken has its mark back.
    assert _marks() == {(into, WALLET)}


def test_a_link_rule_keeps_the_marks_of_every_pair_it_links(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    _account(admin_client, JAR)
    pairs = []
    for days in (60, 30, 2):
        out = _row(admin_client, "-60.00", "posted", account=WALLET, days=-days)
        into = _row(admin_client, "60.00", "posted", account=JAR, days=-days)
        for row in (out, into):
            _ok(_mark(admin_client, row))
        pairs.append((out, into))
    out, into = pairs[-1]
    preview = _ok(
        admin_client.post(
            "/matching/link-preview", json={"transaction_ids": [out, into], "counts": True}
        )
    )
    assert preview["earlier"] == 2
    _join(admin_client, out, into, create_rule=True, link_earlier=True, confirm_links=2)
    assert len(_actions("transfer.confirm")) + len(_actions("transfer.auto_link")) == 3
    assert _not_cleared(admin_client, WALLET) == _not_cleared(admin_client, JAR) == set()


def test_linking_file_rows_changes_neither_side(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    jar = _account(admin_client, JAR)
    _qif(admin_client, [("-60.00", "X", 20), ("-1.00", "X", 20)])
    # One became a transfer first and takes in the other file's row.
    row = _by_amount(admin_client, "-1.00")["id"]
    _ok(admin_client.patch(f"/transactions/{row}", json={"category": f"[{JAR}]"}))
    assert _not_cleared(admin_client, JAR) == {row}
    _qif(admin_client, [("60.00", "X", 20), ("1.00", "X", 20)], account=JAR)
    assert _actions("transfer.absorb")
    _join(
        admin_client,
        _by_amount(admin_client, "-60.00")["id"],
        _by_amount(admin_client, "60.00", JAR)["id"],
    )
    assert _settled(wallet, monkeypatch) == _settled(jar, monkeypatch) == set()


def test_linking_keeps_a_row_the_file_left_uncleared_on_the_list(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _account(admin_client, JAR)
    _qif(admin_client, [("60.00", "", 20), ("-1.00", "X", 20)])
    row = _by_amount(admin_client, "60.00")["id"]
    _ok(admin_client.post(f"/expected/{row}/settle", json={}))
    out = _row(admin_client, "-60.00", "posted", account=JAR, days=-20)
    merged = _join(admin_client, out, row)
    assert _not_cleared(admin_client, WALLET) == {merged}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(merged)}
    _unlink(admin_client, merged)
    assert _not_cleared(admin_client, WALLET) == {row}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(row)}


def test_a_match_carries_the_mark_and_its_undo_gives_it_back(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    entry = _row(admin_client, "-8.00", "pending", account=WALLET, days=-3)
    kept = _row(admin_client, "-8.00", "posted", account=WALLET, days=-2)
    _ok(_mark(admin_client, entry))
    for own_mark in (False, True):
        if own_mark:
            _ok(_mark(admin_client, kept))
        match = _ok(
            admin_client.post("/matching/match", json={"expected_id": entry, "posted_id": kept})
        )
        assert _not_cleared(admin_client, WALLET) == set()
        _ok(admin_client.post(f"/matching/{match['id']}/unmatch"))
        assert _marks() == ({(entry, WALLET), (kept, WALLET)} if own_mark else {(entry, WALLET)})
        assert _not_cleared(admin_client, WALLET) == (set() if own_mark else {kept})


def test_the_copy_an_undone_match_leaves_of_an_uncleared_file_row_is_listed(
    wallet: uuid.UUID, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "", 4)])
    (check,) = _not_cleared(admin_client, WALLET)
    paid = _row(admin_client, "-8.00", "posted", account=WALLET, days=-3)
    match = _ok(
        admin_client.post("/matching/match", json={"expected_id": check, "posted_id": paid})
    )
    assert _not_cleared(admin_client, WALLET) == {paid}
    _ok(admin_client.post(f"/matching/{match['id']}/unmatch"))
    assert _not_cleared(admin_client, WALLET) == {check, paid}
    assert _settled(wallet, monkeypatch) == {uuid.UUID(check), uuid.UUID(paid)}
    default = _ok(
        admin_client.get(
            "/transactions",
            params={"account": WALLET, "status": ["pending", "posted", "unmatched"]},
        )
    )
    assert check in {i["id"] for i in default["items"]}
    # Reconcile posts it, as it does the file's own row.
    _ok(_mark(admin_client, check))
    assert _register(admin_client, check, WALLET)["status"] == "posted"
    assert _not_cleared(admin_client, WALLET) == {paid}


@pytest.mark.parametrize("how", ["posted here", "made a transfer"])
def test_losing_the_feed_marks_a_file_row_inside_its_coverage(
    wallet: uuid.UUID,
    connected: Connected,
    admin_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    jar = _account(admin_client, JAR)
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "", 4)])
    if how == "posted here":
        row, account_id, path = _by_amount(admin_client, "-8.00")["id"], wallet, WALLET
        _ok(admin_client.post(f"/expected/{row}/settle", json={}))
    else:
        row, account_id, path = _by_amount(admin_client, "-7.00")["id"], jar, JAR
        _ok(admin_client.patch(f"/transactions/{row}", json={"category": f"[{JAR}]"}))
    with db.get_sessionmaker().begin() as session:
        account = session.get_one(Account, account_id)
        account.connection_id, account.external_id = connected[1], "BANK-X"
        account.feed_start = today() - timedelta(days=30)
    assert _register(admin_client, row, path)["clearing_status"] is None
    with db.get_sessionmaker().begin() as session:
        marked = clearing.leave_feed(session, session.get_one(Account, account_id), today())
    assert marked == [uuid.UUID(row)]
    assert _register(admin_client, row, path)["clearing_marked"] is True
    assert _settled(account_id, monkeypatch) == set()


def test_a_pending_split_waits_for_no_bank_in_the_register_without_a_feed(
    wallet: uuid.UUID, connected: Connected, admin_client: TestClient
) -> None:
    row = _row(admin_client, "-23.40", "pending", account=WALLET, days=-2)
    lines = [
        {"category": GROCERIES, "amount": "-10.00"},
        {"category": f"[{PATH}]", "amount": "-13.40"},
    ]
    _ok(admin_client.put(f"/transactions/{row}/split", json={"lines": lines}))
    assert _register(admin_client, row, WALLET)["unmatched"] is None
    assert _register(admin_client, row, PATH)["unmatched"] is not None


def test_the_mark_of_a_later_file_is_in_its_audit_entry(
    wallet: uuid.UUID, admin_client: TestClient
) -> None:
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "", 4)])
    assert all("marked_cleared" not in a.before_after["after"] for a in _posted_by_a_file())
    _qif(admin_client, [("-7.00", "X", 5), ("-8.00", "X", 4)])
    assert _posted_by_a_file()[-1].before_after["after"]["marked_cleared"] == [str(wallet)]


def _posted_by_a_file() -> list[AuditLog]:
    return [
        a
        for a in _actions("transaction.posted")
        if a.before_after["after"].get("source", "").endswith(".import")
    ]
