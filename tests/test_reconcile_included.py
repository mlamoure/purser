# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Reconciling with chosen transactions (issue #1612, decision 457).

The caller names which of the account's not cleared transactions the bank's
figure includes. The figure is compared with the cleared balance plus those;
committing marks them cleared, except one the bank still lists as pending. A
manual transaction cleared this way still waits for its bank row, like the same
one unmarked, and once that row has matched it the money counts once.

Synthetic data only, dated from the pinned clock.
"""

import threading
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from purser import clearing, db, ledger, matching, reconciliation
from purser.core import ledger as core
from purser.models import Account, AuditLog, Connection, Event, Transaction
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
    OTHER,
    WALLET,
    _actions,
    _mark,
    _not_cleared,
    _ok,
    _other_fed,
    _row,
    _summary,
)
from tests.test_reconciliation import _amounts, _commit_token

live_server = test_mcp.live_server
Connected = tuple[uuid.UUID, uuid.UUID]


def _list(client: TestClient, account_id: uuid.UUID, as_of: date | None = None) -> dict[str, Any]:
    params = {"as_of": as_of.isoformat()} if as_of else {}
    return dict(_ok(client.get(f"/accounts/{account_id}/not-cleared", params=params)))


def _reconcile(
    client: TestClient,
    account_id: uuid.UUID,
    figure: str,
    included: list[str] | None,
    *,
    as_of: date | None = None,
    **body: Any,
) -> Any:
    chosen = {} if included is None else {"included_ids": included}
    return client.post(
        f"/accounts/{account_id}/reconcile",
        json={
            "as_of": (as_of or today()).isoformat(),
            "statement_balance": figure,
            **chosen,
            **body,
        },
    )


def _transfer(client: TestClient, amount: str, status: str, *, days: int = 0) -> str:
    return str(
        _ok(
            client.post(
                "/transactions/transfer",
                json={
                    "from_account": PATH,
                    "to_account": OTHER,
                    "amount": amount,
                    "date": (today() + timedelta(days=days)).isoformat(),
                    "status": status,
                },
            )
        )["id"]
    )


def _public(tx_id: str) -> str:
    with db.get_sessionmaker()() as session:
        return str(session.get_one(Transaction, uuid.UUID(tx_id)).stable_id)


def _uncategorized(amount: str, raw: uuid.UUID, *, payee: str | None = None) -> None:
    """A posted bank row as a sync leaves it: with no category yet."""
    with db.get_sessionmaker().begin() as session:
        none = ledger.ensure_category_path(session, "expenses.uncategorized", actor_token_id=None)
        ledger.create_flat_transaction(
            session,
            account_ref=PATH,
            category_ref=str(none.id),
            amount=Decimal(amount),
            date=today(),
            payee_name=payee,
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=raw,
            content_hash=uuid.uuid4().hex,
        )


def _balances(client: TestClient, account_id: uuid.UUID) -> tuple[Decimal, Decimal]:
    """Purser's balance and its cleared part."""
    summary = _summary(client, account_id)
    return Decimal(summary["purser_balance"]), Decimal(summary["cleared_balance"])


@pytest.fixture
def checking(connected: Connected, admin_client: TestClient) -> dict[str, Any]:
    """The mock-up's account: 2,400.00 cleared and five transactions that are
    not, one of each kind, against an online balance of 1,900.00."""
    account_id, connection_id = connected
    _other_fed(connection_id)
    raw = _archive(
        connection_id, [_bank(balance="1900.00", **{"balance-date": today().isoformat()})]
    )
    _feed_transaction("2400.00", core.Status.POSTED, raw)
    return {
        "account": account_id,
        "raw": raw,
        "pending": _public(_feed_transaction("-77.50", core.Status.PENDING, raw)),
        "transfer": _transfer(admin_client, "500.00", "pending", days=-1),
        "manual": _row(admin_client, "-180.00", "pending", days=-2),
        "deposit": _row(admin_client, "200.00", "pending", days=-4),
        "posted": _row(admin_client, "-12.50", "posted", days=-3),
    }


# ---------------------------------------------------------------------------
# The list a client shows
# ---------------------------------------------------------------------------


def test_the_list_names_each_kind_and_the_online_balance(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    account_id = checking["account"]
    _ok(admin_client.put(f"/transactions/{checking['manual']}/memo", json={"memo": "Check 1042"}))
    listed = _list(admin_client, account_id)
    assert listed["as_of"] == today().isoformat()
    assert Decimal(listed["cleared_balance"]) == Decimal("2400.00")
    assert listed["currency"] == "USD"
    assert listed["online_balance"] == {
        "balance": "1900.0000",
        "statement_balance": "1900.0000",
        "balance_date": today().isoformat(),
        "includes_pending": True,
    }
    kinds = {i["transaction_id"]: (i["kind"], i["kind_label"]) for i in listed["items"]}
    assert kinds == {
        checking["pending"]: ("pending_at_bank", "Pending at the bank"),
        checking["transfer"]: ("transfer", "Transfer"),
        checking["manual"]: ("manual_transaction", "Manual transaction"),
        checking["deposit"]: ("manual_transaction", "Manual transaction"),
        checking["posted"]: ("manual_transaction", "Manual transaction"),
    }
    assert [i["date"] for i in listed["items"]] == sorted(
        (i["date"] for i in listed["items"]), reverse=True
    )
    items = {i["transaction_id"]: i for i in listed["items"]}
    assert items[checking["manual"]]["memo"] == "Check 1042"
    assert Decimal(items[checking["manual"]]["amount"]) == Decimal("-180.00")
    assert items[checking["transfer"]]["transfer_account"] == "Other fed"
    assert Decimal(items[checking["transfer"]]["amount"]) == Decimal("-500.00")
    assert items[checking["manual"]]["transfer_account"] is None

    # A statement's date leaves out what is dated after it.
    earlier = _list(admin_client, account_id, today() - timedelta(days=3))
    assert {i["transaction_id"] for i in earlier["items"]} == {
        checking["deposit"],
        checking["posted"],
    }
    assert Decimal(earlier["cleared_balance"]) == 0  # the bank's row is dated today


def test_the_pending_setting_and_the_card_sign(
    connected: Connected, admin_client: TestClient
) -> None:
    account_id, connection_id = connected
    with db.get_sessionmaker().begin() as session:
        account = session.get_one(Account, account_id)
        account.type, account.drift_basis_override = "credit_card", "posted_only"
    assert _list(admin_client, account_id)["online_balance"] is None  # no sync yet
    on = today() - timedelta(days=1)
    _archive(connection_id, [_bank(balance="-45.10", **{"balance-date": on.isoformat()})])
    listed = _list(admin_client, account_id)
    assert listed["as_of"] == on.isoformat()
    assert listed["online_balance"] == {
        "balance": "-45.1000",
        "statement_balance": "45.1000",
        "balance_date": on.isoformat(),
        "includes_pending": False,
    }


def test_an_unknown_account_is_not_found(admin_client: TestClient) -> None:
    assert admin_client.get(f"/accounts/{uuid.uuid4()}/not-cleared").status_code == 404


# ---------------------------------------------------------------------------
# The comparison and what committing does
# ---------------------------------------------------------------------------


def test_the_named_transactions_make_the_figure(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    """2,400.00 cleared, less the 500.00 transfer, is the bank's 1,900.00."""
    account_id = checking["account"]
    nothing = _ok(_reconcile(admin_client, account_id, "1900.00", [], dry_run=True))
    assert Decimal(nothing["cleared_balance"]) == Decimal("2400.00")
    assert (Decimal(nothing["included_total"]), nothing["included_count"]) == (0, 0)
    assert Decimal(nothing["adjustment"]) == Decimal("-500.00")

    before = _balances(admin_client, account_id)
    dry = _ok(_reconcile(admin_client, account_id, "1900.00", [checking["transfer"]], dry_run=True))
    assert Decimal(dry["included_total"]) == Decimal("-500.00")
    assert dry["included_count"] == dry["rows_cleared"] == 1
    assert Decimal(dry["ledger_balance"]) == Decimal("1900.00")
    assert Decimal(dry["adjustment"]) == 0
    assert _balances(admin_client, account_id) == before
    assert _actions("account.reconcile") == []

    done = _ok(_reconcile(admin_client, account_id, "1900.00", [checking["transfer"]]))
    assert done["reconciliation_id"] is not None and done["adjustment_tx_id"] is None
    assert {**done, "reconciliation_id": None, "dry_run": True} == dry
    assert checking["transfer"] not in _not_cleared(admin_client)
    # The other account's side of the transfer still waits for its own bank.
    assert checking["transfer"] in _not_cleared(admin_client, OTHER)
    assert _balances(admin_client, account_id) == (before[0], Decimal("1900.00"))
    (row,) = _actions("account.reconcile")
    after = row.before_after["after"]
    assert after["included"] == after["cleared"] == [checking["transfer"]]
    assert after["cleared_balance"] == "2400.0000"
    with db.get_sessionmaker()() as session:
        (sent,) = session.scalars(select(Event).where(Event.type == "account.reconciled"))
        assert sent.payload["adjustment"] == "0.0000"


def test_a_pending_at_the_bank_counts_and_is_not_marked(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    account_id = checking["account"]
    chosen = [checking["pending"], checking["manual"]]
    done = _ok(_reconcile(admin_client, account_id, "2142.50", chosen))
    assert (done["included_count"], done["rows_cleared"]) == (2, 1)
    assert Decimal(done["adjustment"]) == 0
    listed = {i["transaction_id"]: i["kind"] for i in _list(admin_client, account_id)["items"]}
    assert listed[checking["pending"]] == "pending_at_bank"
    assert checking["manual"] not in listed
    assert checking["posted"] in listed  # not named, so not marked


def test_the_difference_is_one_adjustment(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    account_id = checking["account"]
    done = _ok(
        _reconcile(
            admin_client, account_id, "1900.00", [checking["manual"]], basis="pending_inclusive"
        )
    )
    assert Decimal(done["adjustment"]) == Decimal("-320.00")
    assert done["adjustment_tx_id"] is not None
    assert Decimal(done["balance_today"]) == Decimal("1900.00")
    # The basis is recorded and changes no figure.
    assert done["basis"] == "pending_inclusive"
    assert Decimal(done["ledger_balance"]) == Decimal("2220.00")
    assert Decimal(_list(admin_client, account_id)["cleared_balance"]) == Decimal("1900.00")
    again = _ok(_reconcile(admin_client, account_id, "1900.00", []))
    assert Decimal(again["adjustment"]) == 0


def test_an_id_that_is_not_in_the_list_is_refused_by_name(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    account_id = checking["account"]
    cleared = _public(_feed_transaction("-3.00", core.Status.POSTED, checking["raw"]))
    on_other = _row(admin_client, "-4.00", "pending", account=OTHER, days=-1)
    unknown = str(uuid.uuid4())
    for bad in (cleared, on_other, unknown):
        for dry_run in (True, False):
            refused = _reconcile(
                admin_client, account_id, "0", [checking["manual"], bad], dry_run=dry_run
            )
            assert refused.status_code == 422, refused.text
            assert bad in refused.json()["detail"]
            assert checking["manual"] not in refused.json()["detail"]
    # Dated after the statement.
    late = _reconcile(
        admin_client, account_id, "0", [checking["manual"]], as_of=today() - timedelta(days=3)
    )
    assert late.status_code == 422 and checking["manual"] in late.json()["detail"]
    assert _actions("account.reconcile") == []
    assert checking["manual"] in _not_cleared(admin_client)


def test_a_transfer_not_entered_yet_is_entered_when_named(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    """A transfer recorded as ``expected`` counts on neither account until the
    person says the bank's balance has it."""
    account_id = checking["account"]
    expected = _transfer(admin_client, "60.00", "expected", days=-1)
    before = _balances(admin_client, account_id)
    dry = _ok(_reconcile(admin_client, account_id, "2340.00", [expected], dry_run=True))
    assert Decimal(dry["included_total"]) == Decimal("-60.00")
    assert Decimal(dry["adjustment"]) == 0
    done = _ok(_reconcile(admin_client, account_id, "2340.00", [expected]))
    assert Decimal(done["adjustment"]) == 0
    assert _ok(admin_client.get(f"/transactions/{expected}"))["status"] == "pending"
    assert _balances(admin_client, account_id) == (before[0] - 60, Decimal("2340.00"))
    assert expected in _not_cleared(admin_client, OTHER)


def test_without_the_list_a_marked_manual_transaction_counts_as_posted(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    """The bank's posted balance has its money, so a later plain reconcile to
    that balance posts nothing for it."""
    account_id = checking["account"]
    _ok(_reconcile(admin_client, account_id, "2220.00", [checking["manual"]]))
    # Posted: 2,400.00, the marked 180.00 and the posted 12.50 no bank row backs.
    plain = _ok(_reconcile(admin_client, account_id, "2207.50", None, dry_run=True))
    assert Decimal(plain["adjustment"]) == 0
    assert plain["cleared_balance"] is plain["included_total"] is plain["included_count"] is None


def test_a_dry_run_takes_no_lock(checking: dict[str, Any], admin_client: TestClient) -> None:
    account_id = checking["account"]
    seen: list[str] = []

    def record(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    engine = db.get_engine()
    event.listen(engine, "before_cursor_execute", record)
    try:
        _ok(_reconcile(admin_client, account_id, "0", [checking["manual"]], dry_run=True))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert seen and not any("FOR " in s and "UPDATE" in s for s in seen)


# ---------------------------------------------------------------------------
# A cleared transaction and its bank row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["reconcile", "mark"])
def test_a_cleared_manual_transaction_matches_its_bank_row_and_counts_once(
    checking: dict[str, Any], admin_client: TestClient, how: str
) -> None:
    account_id, manual = checking["account"], checking["manual"]
    if how == "reconcile":
        _ok(_reconcile(admin_client, account_id, "2220.00", [manual]))
    else:
        marked = _ok(_mark(admin_client, manual))
        assert (marked["clearing_status"], marked["clearing_marked"]) == ("cleared", True)
        assert marked["status"] == "pending"
    before = _balances(admin_client, account_id)
    assert before[1] == Decimal("2220.00")

    bank = _public(_feed_transaction("-180.00", core.Status.POSTED, checking["raw"]))
    assert _balances(admin_client, account_id) == (before[0] - 180, before[1] - 180)
    _ok(admin_client.post("/matching/run"))
    assert _balances(admin_client, account_id) == before
    assert manual not in _not_cleared(admin_client)
    row = _ok(admin_client.get(f"/transactions/{bank}"))
    assert (row["clearing_status"], row["clearing_marked"]) == ("cleared", False)
    # The bank's figure as it was reconciled still agrees.
    again = _ok(_reconcile(admin_client, account_id, "2220.00", [], dry_run=True))
    assert Decimal(again["adjustment"]) == 0

    # Taking the match back gives back the entry with its mark.
    with db.get_sessionmaker()() as session:
        from purser.models import Match

        (match_id,) = session.scalars(select(Match.id).where(Match.state == "confirmed"))
    _ok(admin_client.post(f"/matching/{match_id}/unmatch"))
    reopened = _ok(admin_client.get(f"/transactions/{manual}"))
    assert (reopened["status"], reopened["clearing_marked"]) == ("pending", True)


def test_a_question_about_a_cleared_manual_transaction_is_still_asked(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    """Two bank rows fit it, so matching proposes one, as for any other."""
    manual = checking["manual"]
    _ok(_mark(admin_client, manual))
    for _ in range(2):
        _feed_transaction("-180.00", core.Status.POSTED, checking["raw"])
    _ok(admin_client.post("/matching/run"))
    report = _ok(admin_client.get("/matching/unmatched", params={"direction": "expected"}))
    (entry,) = [r for r in report if r["transaction_id"] == manual]
    assert entry["has_proposed_match"] is True


def test_a_cleared_transfer_side_takes_its_bank_row_and_counts_once(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    account_id, transfer = checking["account"], checking["transfer"]
    _ok(_mark(admin_client, transfer, account=PATH))
    before = _balances(admin_client, account_id)
    assert before[1] == Decimal("1900.00")
    _uncategorized("-500.00", checking["raw"])
    matching.run_matching_job()  # the whole pass: linking transfers too
    assert _balances(admin_client, account_id) == before
    detail = _ok(admin_client.get(f"/transactions/{transfer}", params={"account": PATH}))
    assert detail["status"] == "posted"
    assert transfer in _not_cleared(admin_client, OTHER)


def test_a_cleared_split_line_takes_its_bank_row_and_counts_once(
    connected: Connected, admin_client: TestClient
) -> None:
    account_id, connection_id = connected
    raw = _archive(connection_id, [_bank(balance="200", **{"balance-date": today().isoformat()})])
    _ok(admin_client.post("/accounts", json={"name": "Wallet", "type": "cash", "path": WALLET}))
    pay = _row(admin_client, "1000.00", account=WALLET, days=-3)
    split = str(
        _ok(
            admin_client.put(
                f"/transactions/{pay}/split",
                json={
                    "lines": [
                        {"category": GROCERIES, "amount": "1200.00"},
                        {"category": f"[{PATH}]", "amount": "-200.00"},
                    ]
                },
            )
        )["transaction_id"]
    )
    (item,) = _list(admin_client, account_id)["items"]
    assert (item["transaction_id"], item["kind"]) == (split, "split")
    assert Decimal(item["amount"]) == Decimal("200.00")
    done = _ok(_reconcile(admin_client, account_id, "200.00", [split]))
    assert (done["rows_cleared"], Decimal(done["adjustment"])) == (1, 0)
    assert _not_cleared(admin_client) == set()
    before = _balances(admin_client, account_id)
    assert before == (Decimal(200), Decimal(200))

    # The line can still be merged with its bank row.
    row = _feed_transaction("200.00", core.Status.POSTED, raw)
    (waiting,) = _ok(admin_client.get("/merges", params={"account": PATH}))
    assert [e["transaction_id"] for e in waiting["entries"]] == [split]
    _ok(
        admin_client.post(
            "/merges",
            json={"account": PATH, "entries": [{"transaction_id": split}], "row_ids": [row]},
        )
    )
    assert _balances(admin_client, account_id) == before


def test_an_entered_occurrence_is_listed_marked_and_matched(
    connected: Connected, admin_client: TestClient
) -> None:
    account_id, connection_id = connected
    raw = _archive(
        connection_id, [_bank(balance="-42.00", **{"balance-date": today().isoformat()})]
    )
    on = today()
    schedule = _ok(
        admin_client.post(
            "/schedules",
            json={
                "account": PATH,
                "rrule": "FREQ=MONTHLY",
                "dtstart": on.isoformat(),
                "amount": "-42.00",
                "autopost_policy": "wait_for_match",
                "payee": "Synthetic Water",
                "category": GROCERIES,
            },
        )
    )
    instances = _ok(admin_client.get(f"/schedules/{schedule['id']}"))["instances"]
    (occurrence,) = [i["transaction_id"] for i in instances if i["date"] == on.isoformat()]
    # Planned, it is no transaction of the account yet.
    assert _list(admin_client, account_id)["items"] == []
    _ok(admin_client.post(f"/expected/{occurrence}/enter"))
    (item,) = _list(admin_client, account_id)["items"]
    assert (item["kind"], item["payee"]) == ("scheduled", "Synthetic Water")
    done = _ok(_reconcile(admin_client, account_id, "-42.00", [item["transaction_id"]]))
    assert (done["rows_cleared"], Decimal(done["adjustment"])) == (1, 0)
    before = _balances(admin_client, account_id)
    assert before == (Decimal(-42), Decimal(-42))
    _feed_transaction("-42.00", core.Status.POSTED, raw, description="SYNTHETIC WATER CO")
    _ok(admin_client.post("/matching/run"))
    assert _balances(admin_client, account_id) == before


def _report(client: TestClient, tx_id: str) -> tuple[bool, str | None]:
    """Whether the unmatched report calls the entry late, and where Needs
    attention lists it."""
    rows = _ok(client.get("/matching/unmatched", params={"direction": "expected"}))
    (row,) = [r for r in rows if r["transaction_id"] == tx_id]
    return row["late"], row["attention"]


def _register(client: TestClient, tx_id: str, account: str) -> dict[str, Any]:
    items = _ok(client.get("/transactions", params={"account": account}))["items"]
    (row,) = [i for i in items if i["id"] == tx_id]
    return dict(row)


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("bank", ["-182.50", "-180.00"])
def test_a_cleared_entry_matching_cannot_pair_is_still_in_needs_attention(
    connected: Connected, admin_client: TestClient, marked: bool, bank: str
) -> None:
    """A tip, or a bank date outside the window: both transactions count, so
    a person must see the entry, marked or not, to match it by hand."""
    account_id, connection_id = connected
    raw = _archive(connection_id, [_bank(balance=bank, **{"balance-date": today().isoformat()})])
    manual = _row(admin_client, "-180.00", "pending", days=-30)
    if marked:
        done = _ok(_reconcile(admin_client, account_id, "-180.00", [manual]))
        assert Decimal(done["adjustment"]) == 0
    _feed_transaction(bank, core.Status.POSTED, raw)
    _ok(admin_client.post("/matching/run"))
    assert _balances(admin_client, account_id)[0] == Decimal(bank) - 180
    assert _report(admin_client, manual) == (True, "unmatched_entry")
    with db.get_sessionmaker()() as session:
        assert matching.late_expected_count(session, entries=True) == 1
    row = _register(admin_client, manual, PATH)
    assert row["unmatched"] == "hand_entry" and row["waiting_for_bank"] is True
    assert row["clearing_status"] == ("cleared" if marked else "not_cleared")
    # Only what is cleared differs.
    assert (manual in _not_cleared(admin_client)) is not marked


def test_a_marked_transfer_remains_unmatched_until_bank_receipts_arrive(
    connected: Connected, admin_client: TestClient
) -> None:
    _, connection_id = connected
    _other_fed(connection_id)
    transfer = _transfer(admin_client, "60.00", "pending", days=-30)
    assert _report(admin_client, transfer) == (False, None)
    for account in (PATH, OTHER):
        _ok(_mark(admin_client, transfer, account=account))
        assert transfer not in _not_cleared(admin_client, account)
        assert _report(admin_client, transfer) == (False, None)
        assert _register(admin_client, transfer, account)["unmatched"] == "transfer_side"


def test_a_scheduled_transfer_reads_the_same_marked_but_for_its_clearing(
    checking: dict[str, Any], admin_client: TestClient
) -> None:
    """Posted by the first account's bank row, its other side still waits."""
    schedule = _ok(
        admin_client.post(
            "/schedules",
            json={
                "account": PATH,
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": "-42.00",
                "autopost_policy": "wait_for_match",
                "payee": "Synthetic Save",
                "counterparty_account": OTHER,
            },
        )
    )
    instances = _ok(admin_client.get(f"/schedules/{schedule['id']}"))["instances"]
    (transfer,) = [i["transaction_id"] for i in instances if i["date"] == today().isoformat()]
    _ok(admin_client.post(f"/expected/{transfer}/enter"))
    _uncategorized("-42.00", checking["raw"], payee="Synthetic Save")
    matching.run_matching_job()
    before = _register(admin_client, transfer, OTHER)
    assert (before["status"], before["unmatched"]) == ("posted", "transfer_side")
    assert before["clearing_status"] == "not_cleared"
    _ok(_mark(admin_client, transfer, account=OTHER))
    after = _register(admin_client, transfer, OTHER)
    clearing_fields = ("clearing_status", "clearing_marked", "clearing_date", "transfer_clearing")
    assert {k: v for k, v in after.items() if k not in clearing_fields} == {
        k: v for k, v in before.items() if k not in clearing_fields
    }
    assert (after["clearing_status"], after["clearing_marked"]) == ("cleared", True)
    assert transfer not in _not_cleared(admin_client, OTHER)


# ---------------------------------------------------------------------------
# What cannot be marked cannot be named
# ---------------------------------------------------------------------------


def test_a_reconcile_refuses_what_a_single_mark_refuses(
    connected: Connected, admin_client: TestClient
) -> None:
    """A loan follows its lender's balance and has no clearing marks."""
    account_id, connection_id = connected
    loan = "liabilities.loan"
    with db.get_sessionmaker().begin() as session:
        loan_id = ledger.create_account(
            session,
            name="Loan",
            type_="loan",
            path=loan,
            connection_id=connection_id,
            external_id="BANK-LOAN",
            actor_token_id=None,
        ).id
    payment = _row(admin_client, "100.00", "pending", account=loan, days=-1)
    ahead = _row(admin_client, "-7.00", days=2)
    listed = _list(admin_client, loan_id)
    assert (listed["items"], listed["online_balance"]) == ([], None)
    assert Decimal(listed["cleared_balance"]) == Decimal("100.00")
    for on, tx_id in ((loan_id, payment), (account_id, ahead)):
        alone = _mark(admin_client, tx_id)
        assert alone.status_code == 422
        for dry_run in (True, False):
            refused = _reconcile(admin_client, on, "0", [tx_id], dry_run=dry_run)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"] == f"transaction {tx_id}: {alone.json()['detail']}"
    # It still reconciles: its whole balance is cleared.
    done = _ok(_reconcile(admin_client, loan_id, "-100.00", []))
    assert Decimal(done["adjustment"]) == 0


def test_a_date_ahead_is_refused_by_the_list_too(
    connected: Connected, admin_client: TestClient
) -> None:
    account_id, _ = connected
    ahead = today() + timedelta(days=1)
    listed = admin_client.get(
        f"/accounts/{account_id}/not-cleared", params={"as_of": ahead.isoformat()}
    )
    refused = _reconcile(admin_client, account_id, "0", [], as_of=ahead)
    assert listed.status_code == refused.status_code == 422
    assert listed.json()["detail"] == refused.json()["detail"]


# ---------------------------------------------------------------------------
# One ledger per call
# ---------------------------------------------------------------------------


def test_a_write_between_the_reads_of_a_dry_run_is_not_half_seen(
    connected: Connected, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id, _ = connected
    read = clearing.open_items
    added: list[str] = []

    def add_first(*args: Any) -> Any:
        if not added:
            added.append(_row(admin_client, "-25.00", "pending", days=-1))
        return read(*args)

    monkeypatch.setattr(clearing, "open_items", add_first)
    dry = _ok(_reconcile(admin_client, account_id, "0", [], dry_run=True))
    assert added
    assert (Decimal(dry["cleared_balance"]), Decimal(dry["adjustment"])) == (0, 0)


def test_a_write_waits_for_a_reconcile_that_is_reading(
    connected: Connected, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id, _ = connected
    read = clearing.open_items
    writer = threading.Thread(target=_row, args=(admin_client, "-25.00", "pending"))
    waited: list[bool] = []

    def add_first(*args: Any) -> Any:
        if not waited:
            writer.start()
            writer.join(timeout=1.0)
            waited.append(writer.is_alive())
        return read(*args)

    monkeypatch.setattr(clearing, "open_items", add_first)
    done = _ok(_reconcile(admin_client, account_id, "0", []))
    writer.join(timeout=15)
    assert waited == [True] and not writer.is_alive()
    assert (Decimal(done["cleared_balance"]), Decimal(done["adjustment"])) == (0, 0)
    assert done["adjustment_tx_id"] is None
    listed = _list(admin_client, account_id)
    assert Decimal(listed["cleared_balance"]) == 0
    assert [Decimal(i["amount"]) for i in listed["items"]] == [Decimal("-25.00")]


# ---------------------------------------------------------------------------
# The arithmetic
# ---------------------------------------------------------------------------

KINDS = ("bank_posted", "bank_pending", "manual", "posted")


class TestIncludedProperties:
    @settings(
        max_examples=30,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(
        type_=st.sampled_from(["checking", "credit_card"]),
        rows=st.lists(
            st.tuples(st.integers(0, 12), _amounts, st.sampled_from(KINDS), st.booleans()),
            max_size=7,
        ),
        days_back=st.integers(0, 12),
        statement=st.decimals(
            min_value=Decimal(-2000), max_value=Decimal(2000), allow_nan=False, places=2
        ),
        basis=st.sampled_from(reconciliation.BASES),
    )
    def test_the_figure_is_reached_and_only_the_named_are_marked(
        self,
        db_session: Session,
        type_: str,
        rows: list[tuple[int, Decimal, str, bool]],
        days_back: int,
        statement: Decimal,
        basis: str,
    ) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        connection = Connection(provider="simplefin", status="active")
        db_session.add(connection)
        db_session.flush()
        account = ledger.create_account(
            db_session,
            name=f"Fed {suffix}",
            type_=type_,
            path=f"assets.fed_{suffix}",
            connection_id=connection.id,
            external_id=f"BANK-{suffix}",
            actor_token_id=token.id,
        )
        category = ledger.ensure_category_path(
            db_session, f"expenses.seed_{suffix}", actor_token_id=token.id
        )
        raw = _raw(db_session, connection.id)
        as_of = today() - timedelta(days=days_back)
        chosen: list[Transaction] = []
        cleared = Decimal(0)
        total = Decimal(0)
        named_pending = Decimal(0)
        for back, amount, kind, tick in rows:
            bank = kind.startswith("bank")
            on = today() - timedelta(days=back)
            tx = ledger.create_flat_transaction(
                db_session,
                account_ref=str(account.id),
                category_ref=str(category.id),
                amount=amount,
                date=on,
                payee_name="Synthetic Payee",
                requested_status=(
                    core.Status.POSTED if kind.endswith("posted") else core.Status.PENDING
                ),
                origin=core.Origin.IMPORT if bank else core.Origin.HUMAN,
                token=None if bank else token,
                source_fetch_id=raw if bank else None,
                content_hash=uuid.uuid4().hex if bank else None,
            )
            if on > as_of:
                continue
            if kind == "bank_posted":
                cleared += amount
            elif tick:
                chosen.append(tx)
                total += amount
                named_pending += amount if kind == "bank_pending" else 0
        kwargs: dict[str, Any] = {
            "account_id": account.id,
            "as_of": as_of,
            "statement_balance": statement,
            "basis": basis,
            "token": token,
            "included_ids": [tx.stable_id for tx in chosen],
        }
        open_before = set(clearing.open_items(db_session, account, today(), today()))
        inclusive = reconciliation.ledger_balance(
            db_session, account.id, today(), "pending_inclusive"
        )

        dry = reconciliation.reconcile(db_session, dry_run=True, **kwargs)
        assert set(clearing.open_items(db_session, account, today(), today())) == open_before
        done = reconciliation.reconcile(db_session, **kwargs)
        same = ("ledger_balance", "adjustment", "balance_today", "cleared", "included")
        assert {k: getattr(dry, k) for k in same} == {k: getattr(done, k) for k in same}

        target = reconciliation.to_ledger_sign(type_, statement)
        assert done.included is not None
        assert done.included.cleared_balance == cleared
        assert done.included.total == total
        assert done.ledger_balance == cleared + total
        assert done.adjustment == target - cleared - total
        # Only the named ones left the list, less those the bank has pending.
        marked = {tx.id for tx in chosen if tx.origin != "import"}
        assert set(clearing.open_items(db_session, account, today(), today())) == (
            open_before - marked
        )
        # The balance moved by the adjustment alone, and what is cleared now is
        # the figure less the pendings, which clear on their own.
        assert (
            reconciliation.ledger_balance(db_session, account.id, today(), "pending_inclusive")
            == inclusive + done.adjustment
        )
        pendings = [tx.stable_id for tx in chosen if tx.origin == "import"]
        again = reconciliation.reconcile(db_session, **{**kwargs, "included_ids": pendings})
        assert again.adjustment == 0 and again.cleared == ()
        assert again.included is not None
        assert again.included.cleared_balance == target - named_pending


def _raw(session: Session, connection_id: uuid.UUID) -> uuid.UUID:
    from purser import crypto
    from purser.models import RawFetch

    raw = RawFetch(
        connection_id=connection_id,
        content_hash=uuid.uuid4().hex,
        payload_enc=crypto.encrypt_json({"accounts": []}),
    )
    session.add(raw)
    session.flush()
    return raw.id


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


def test_mcp_takes_the_same_list_and_answers_the_same(
    checking: dict[str, Any], admin_client: TestClient, live_server: test_mcp.LiveServer
) -> None:
    account_id = checking["account"]
    # Marked already: listed as pending, and not among what can be named.
    marked = _row(admin_client, "-9.00", "pending", days=-1)
    _ok(_mark(admin_client, marked))
    chosen = [checking["pending"], checking["transfer"]]
    args = {"account": PATH, "as_of": today().isoformat(), "statement_balance": "1813.50"}
    rest = _ok(_reconcile(admin_client, account_id, "1813.50", chosen, dry_run=True))
    listed, dry, plain, refused, done = test_mcp._mcp_call(
        live_server.url,
        _token(admin_client, ["read", "write"]),
        [
            (
                "search_transactions",
                {"account": PATH, "status": ["unmatched", "pending"], "limit": 50},
            ),
            ("reconcile_account", {**args, "included_ids": chosen, "dry_run": True}),
            ("reconcile_account", {**args, "dry_run": True}),
            ("reconcile_account", {**args, "included_ids": [str(account_id)]}),
            ("reconcile_account", {**args, "included_ids": chosen}),
        ],
    )
    assert marked in {i["id"] for i in listed["items"]}
    assert {i["id"] for i in listed["items"] if i["clearing_status"] != "cleared"} == {
        i["transaction_id"] for i in _list(admin_client, account_id)["items"]
    } | {checking["transfer"]}
    for key in ("cleared_balance", "included_total", "ledger_balance", "adjustment"):
        assert Decimal(dry[key]) == Decimal(done[key]) == Decimal(rest[key]), key
    assert dry["included_count"] == rest["included_count"] == 2
    assert dry["rows_cleared"] == done["rows_cleared"] == rest["rows_cleared"] == 1
    assert "cleared_balance" not in plain and "included_count" not in plain
    assert str(account_id) in refused["error"]
    assert done["reconciliation_id"] is not None
    with db.get_sessionmaker()() as session:
        (row,) = session.scalars(select(AuditLog).where(AuditLog.action == "account.reconcile"))
        assert sorted(row.before_after["after"]["included"]) == sorted(chosen)


@pytest.mark.parametrize("basis", ["posted_only", "pending_inclusive"])
def test_a_starting_balance_counts_what_a_person_cleared(
    connected: Connected, admin_client: TestClient, basis: str
) -> None:
    """The bank's figure has the marked entry's money already."""
    account_id, connection_id = connected
    with db.get_sessionmaker().begin() as session:
        session.get_one(Account, account_id).drift_basis_override = basis
    _archive(connection_id, [_bank(balance="1000.00", **{"balance-date": today().isoformat()})])
    _ok(_mark(admin_client, _row(admin_client, "-180.00", "pending", days=-1)))
    waiting = _row(admin_client, "-7.00", "pending", days=-1)
    _ok(admin_client.post(f"/accounts/{account_id}/starting-balance", json={}))
    assert _balances(admin_client, account_id) == (Decimal(993), Decimal(1000))
    assert _not_cleared(admin_client) == {waiting}
