# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""The register's three views (issue #1186 D, DESIGN §5, decision 225):
`GET /transactions?status=unmatched` and `status=upcoming`.

- **Unmatched**: actual entries still waiting for the bank's row: a hand
  entry dated on or before the ledger day, a pending hand-made transfer with
  an unbacked side on a bank-fed account, a split with a waiting entry. Each
  row says which (`unmatched`).
- **Upcoming**: plans: every other open expected row.
- **All activity**: `status=pending&status=posted&status=unmatched`.

Synthetic data only: fictional accounts, payees and amounts, dated from the
pinned clock.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

import purser.db
from tests.conftest import today
from tests.test_matching import _imported
from tests.test_mcp import (
    LiveServer,
    _mcp_call,
    live_server,  # noqa: F401 (fixture re-export)
)

D = Decimal
CHECKING, CARD, PLAN, CASH = (
    "assets.checking",
    "liabilities.card",
    "assets.plan",
    "assets.cash",
)
SALARY, DINING = "income.salary", "expenses.dining"
FED = (CHECKING, CARD, PLAN)


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    """Everyday, the card and the plan have a bank feed; the wallet has none."""
    from purser.models import Account, Connection

    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Rewards Card", "credit_card", CARD),
        ("Example Plan", "savings", PLAN),
        ("Wallet", "cash", CASH),
    ):
        _ok(admin_client.post("/accounts", json={"name": name, "type": type_, "path": path}))
    for name, type_, path in (
        ("Salary", "category_income", SALARY),
        ("Dining", "category_expense", DINING),
    ):
        _ok(admin_client.post("/categories", json={"name": name, "type": type_, "path": path}))
    with purser.db.get_sessionmaker().begin() as session:
        connection = Connection(provider="simplefin")
        session.add(connection)
        session.flush()
        for path in FED:
            account = session.execute(select(Account).where(Account.path == path)).scalar_one()
            account.connection_id = connection.id


def _flat(
    client: TestClient,
    amount: str,
    status: str,
    *,
    days: int = 0,
    account: str = CHECKING,
    category: str = DINING,
    payee: str = "Corner Cafe",
) -> str:
    return str(
        _ok(
            client.post(
                "/transactions",
                json={
                    "account": account,
                    "category": category,
                    "amount": amount,
                    "date": (today() + timedelta(days=days)).isoformat(),
                    "payee": payee,
                    "status": status,
                },
            )
        )["id"]
    )


def _transfer(client: TestClient, to: str, amount: str = "60.00", status: str = "pending") -> str:
    return str(
        _ok(
            client.post(
                "/transactions/transfer",
                json={
                    "from_account": CHECKING,
                    "to_account": to,
                    "amount": amount,
                    "date": (today() - timedelta(days=1)).isoformat(),
                    "status": status,
                },
            )
        )["id"]
    )


def _waiting_split(client: TestClient) -> str:
    """A paycheck a person entered on Everyday and split: 200.00 of it goes
    to the plan, whose own bank row has not arrived. The split's id."""
    pay = _flat(client, "1000.00", "posted", days=-2, category=SALARY, payee="Example Employer")
    split = _ok(
        client.put(
            f"/transactions/{pay}/split",
            json={
                "lines": [
                    {"category": SALARY, "amount": "1200.00"},
                    {"category": f"[{PLAN}]", "amount": "-200.00"},
                ]
            },
        )
    )
    return str(split["transaction_id"])


def _schedule_instance(client: TestClient) -> str:
    schedule = _ok(
        client.post(
            "/schedules",
            json={
                "name": "Water Bill",
                "account": CHECKING,
                "category": DINING,
                "rrule": "FREQ=MONTHLY",
                "amount": "-40.00",
                "payee": "Water Bill",
            },
        )
    )
    return str(_ok(client.get(f"/schedules/{schedule['id']}"))["instances"][0]["transaction_id"])


def _absorb(client: TestClient, engine: Engine, transfer: str, account: str, amount: str) -> None:
    """``account``'s own bank row arrives and joins that side of ``transfer``."""
    from purser import ledger, transfers
    from purser.models import Account

    row = _imported(
        client,
        engine,
        account,
        amount,
        today() - timedelta(days=1),
        "ONLINE PAYMENT",
        "pending",
        content_hash=uuid.uuid4().hex,  # the bank's identity, as the feed gives it
    )
    with purser.db.get_sessionmaker().begin() as session:
        side = session.execute(select(Account).where(Account.path == account)).scalar_one()
        transfers._absorb_row(
            session,
            row=ledger.get_transaction(session, uuid.UUID(row)),
            transfer=ledger.get_transaction(session, uuid.UUID(transfer)),
            account_id=side.id,
            amount=D(amount),
            signal="amount",
            actor_token_id=None,
        )


def _page(
    client: TestClient, statuses: list[str] | None, account: str | None = None, **params: Any
) -> dict[str, Any]:
    query: dict[str, Any] = {"limit": 200, **params}
    if account is not None:
        query["account"] = account
    if statuses is not None:
        query["status"] = statuses
    return dict(_ok(client.get("/transactions", params=query)))


def _ids(client: TestClient, statuses: list[str] | None, account: str | None = None) -> set[str]:
    return {row["id"] for row in _page(client, statuses, account)["items"]}


def _why(
    client: TestClient, statuses: list[str] | None, account: str | None = None
) -> dict[str, str | None]:
    return {row["id"]: row["unmatched"] for row in _page(client, statuses, account)["items"]}


@pytest.mark.usefixtures("seeded")
class TestUnmatched:
    def test_each_kind_is_on_its_account_and_says_why(self, client: TestClient) -> None:
        entry = _flat(client, "-55.00", "expected", payee="Book Shop")
        to_wallet = _transfer(client, CASH)
        split = _waiting_split(client)
        _flat(client, "-12.00", "posted")  # an ordinary row is never unmatched

        assert _why(client, ["unmatched"], CHECKING) == {
            entry: "hand_entry",
            to_wallet: "transfer_side",
        }
        # The wallet has no feed: its side waits for nothing.
        assert _ids(client, ["unmatched"], CASH) == set()
        # The split waits on the plan, not on the account it splits.
        assert _why(client, ["unmatched"], PLAN) == {split: "split_entry"}
        row = _page(client, ["unmatched"], PLAN)["items"][0]
        assert (row["status"], row["split_entry"], D(row["amount"])) == (
            "posted",
            "waiting",
            D("200.00"),
        )
        # Each register tags only what waits on its own account.
        assert _why(client, ["pending", "posted"], CHECKING)[split] is None
        assert _why(client, ["pending", "posted"], CASH) == {to_wallet: None}
        assert _why(client, ["pending", "posted"], PLAN) == {split: "split_entry"}
        # With no account, every account's.
        assert _why(client, ["unmatched"]) == {
            entry: "hand_entry",
            to_wallet: "transfer_side",
            split: "split_entry",
        }

    def test_a_transfer_between_two_fed_accounts_waits_on_each_until_its_row_arrives(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        transfer = _transfer(client, CARD)
        assert _ids(client, ["unmatched"], CHECKING) == {transfer}
        assert _ids(client, ["unmatched"], CARD) == {transfer}

        _absorb(client, migrated_engine, transfer, CARD, "60.00")
        # The card's row backs its side; Everyday's still waits.
        assert _ids(client, ["unmatched"], CARD) == set()
        assert _why(client, ["pending", "posted"], CARD) == {transfer: None}
        assert _why(client, ["unmatched"], CHECKING) == {transfer: "transfer_side"}

        _absorb(client, migrated_engine, transfer, CHECKING, "-60.00")
        assert _ids(client, ["unmatched"]) == set()
        assert _why(client, ["pending", "posted"], CHECKING) == {transfer: None}

    def test_a_transfer_whose_fed_side_took_its_bank_row_is_not_unmatched(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        transfer = _transfer(client, CASH)
        assert _ids(client, ["unmatched"], CHECKING) == {transfer}
        _absorb(client, migrated_engine, transfer, CHECKING, "-60.00")
        assert _ids(client, ["unmatched"], CHECKING) == set()
        assert _ids(client, ["unmatched"]) == set()

    def test_a_transfer_between_two_manual_accounts_is_not_unmatched(
        self, client: TestClient
    ) -> None:
        _ok(client.post("/accounts", json={"name": "Jar", "type": "cash", "path": "assets.jar"}))
        made = _ok(
            client.post(
                "/transactions/transfer",
                json={
                    "from_account": CASH,
                    "to_account": "assets.jar",
                    "amount": "20.00",
                    "date": today().isoformat(),
                    "status": "pending",
                },
            )
        )
        assert _ids(client, ["unmatched"]) == set()
        assert _why(client, ["pending"], CASH) == {made["id"]: None}

    def test_a_posted_transfer_and_a_bank_row_made_a_transfer_are_not_unmatched(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        _transfer(client, CASH, status="posted")
        bank = _imported(
            client, migrated_engine, CHECKING, "-80.00", today(), "ATM WITHDRAWAL", "pending"
        )
        converted = _ok(client.patch(f"/transactions/{bank}", json={"category": f"[{CASH}]"}))
        assert converted["is_transfer"] is True and converted["status"] == "pending"
        assert _ids(client, ["unmatched"]) == set()

    def test_a_split_entry_stops_being_unmatched_when_it_is_kept(self, client: TestClient) -> None:
        split = _waiting_split(client)
        assert _ids(client, ["unmatched"], PLAN) == {split}
        _ok(client.post("/merges/keep", json={"entries": [{"transaction_id": split}]}))
        assert _ids(client, ["unmatched"], PLAN) == set()
        assert _why(client, ["pending", "posted"], PLAN) == {split: None}

    def test_a_hand_entry_dated_ahead_is_a_plan(self, client: TestClient) -> None:
        today_entry = _flat(client, "-55.00", "expected", payee="Book Shop")
        earlier = _flat(client, "-20.00", "expected", days=-3, payee="Hardware Store")
        tomorrow = _flat(client, "-75.00", "expected", days=1, payee="Garden Centre")

        assert _ids(client, ["unmatched"], CHECKING) == {today_entry, earlier}
        assert _ids(client, ["upcoming"], CHECKING) == {tomorrow}
        assert _why(client, ["upcoming"], CHECKING) == {tomorrow: None}
        # hand_entered keeps its meaning: every open hand entry.
        assert _ids(client, ["hand_entered"], CHECKING) == {today_entry, earlier, tomorrow}

    def test_an_agents_entry_counts(self, client: TestClient) -> None:
        token = _ok(client.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]}))
        made = _ok(
            client.post(
                "/transactions",
                headers={"Authorization": f"Bearer {token['token']}"},
                json={
                    "account": CHECKING,
                    "category": DINING,
                    "amount": "-18.00",
                    "date": today().isoformat(),
                    "payee": "Noodle Bar",
                    "status": "expected",
                },
            )
        )
        assert _why(client, ["unmatched"], CHECKING) == {made["id"]: "hand_entry"}


@pytest.mark.usefixtures("seeded")
class TestUpcoming:
    def test_plans_are_upcoming_and_never_unmatched(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        instance = _schedule_instance(client)
        uncleared = _imported(
            client,
            migrated_engine,
            CHECKING,
            "-31.00",
            today() - timedelta(days=4),
            "CHECK 1042",
            "expected",
        )
        ahead = _flat(client, "-75.00", "expected", days=2, payee="Garden Centre")
        actual = _flat(client, "-55.00", "expected", payee="Book Shop")
        _flat(client, "-12.00", "posted")

        upcoming = _ids(client, ["upcoming"], CHECKING)
        assert {instance, uncleared, ahead} <= upcoming and actual not in upcoming
        assert _ids(client, ["unmatched"], CHECKING) == {actual}
        # Together they are every open expected row.
        assert upcoming | {actual} == _ids(client, ["expected"], CHECKING)
        assert _ids(client, ["upcoming", "unmatched"], CHECKING) == upcoming | {actual}
        assert _ids(client, ["expected", "upcoming", "unmatched"], CHECKING) == upcoming | {actual}

    def test_a_settled_entry_leaves_both_views(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        entry = _flat(client, "-55.00", "expected", payee="Book Shop")
        bank = _imported(client, migrated_engine, CHECKING, "-55.00", today(), "BOOK SHOP")
        _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        assert _ids(client, ["unmatched"], CHECKING) == set()
        assert _ids(client, ["upcoming"], CHECKING) == set()


@pytest.mark.usefixtures("seeded")
class TestAllActivity:
    def test_is_pending_posted_and_actual_hand_entries(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        posted = _flat(client, "-12.00", "posted")
        pending = _flat(client, "-30.00", "pending", payee="Hardware Store")
        actual = _flat(client, "-55.00", "expected", payee="Book Shop")
        ahead = _flat(client, "-75.00", "expected", days=1, payee="Garden Centre")
        instance = _schedule_instance(client)
        to_wallet = _transfer(client, CASH)

        everything = _ids(client, ["pending", "posted", "unmatched"], CHECKING)
        assert everything == {posted, pending, actual, to_wallet}
        assert everything == _ids(client, ["pending", "posted"], CHECKING) | {actual}
        assert not {ahead, instance} & everything
        # The secondary filter: All, Pending, Posted.
        assert _ids(client, ["pending", "unmatched"], CHECKING) == {pending, actual, to_wallet}
        assert _ids(client, ["posted"], CHECKING) == {posted}
        # Each row carries its tag in the All activity view too.
        assert _why(client, ["pending", "posted", "unmatched"], CHECKING) == {
            posted: None,
            pending: None,
            actual: "hand_entry",
            to_wallet: "transfer_side",
        }

    def test_pages_and_totals(self, client: TestClient) -> None:
        entries = [
            _flat(client, f"-{n}.00", "expected", days=-n, payee=f"Shop {n}") for n in range(1, 6)
        ]
        transfer = _transfer(client, CASH)
        split = _waiting_split(client)
        _flat(client, "-12.00", "posted")

        seen: list[str] = []
        for offset in range(0, 8, 2):
            page = _page(client, ["unmatched"], limit=2, offset=offset)
            assert page["total"] == 7
            seen += [row["id"] for row in page["items"]]
        assert len(seen) == 7 and set(seen) == {*entries, transfer, split}
        # Newest first, as every register page.
        assert seen == [row["id"] for row in _page(client, ["unmatched"])["items"]]
        # A search narrows the same set.
        found = _page(client, ["unmatched"], CHECKING, q='"shop 3"')
        assert (found["total"], [r["id"] for r in found["items"]]) == (1, [entries[2]])
        assert _page(client, ["unmatched"], CHECKING, q="status:posted")["total"] == 0

    def test_the_default_listing_is_unchanged(self, client: TestClient) -> None:
        posted = _flat(client, "-12.00", "posted")
        _flat(client, "-55.00", "expected", payee="Book Shop")
        assert _ids(client, None, CHECKING) == {posted}


class TestMcp:
    def test_the_list_tool_takes_both_views(
        self,
        seeded: None,
        client: TestClient,
        live_server: LiveServer,
    ) -> None:
        actual = _flat(client, "-55.00", "expected", payee="Book Shop")
        ahead = _flat(client, "-75.00", "expected", days=1, payee="Garden Centre")
        to_wallet = _transfer(client, CASH)
        token = _ok(client.post("/tokens", json={"name": "my-agent", "scopes": ["read"]}))["token"]
        unmatched, upcoming, everything = _mcp_call(
            live_server.url,
            token,
            [
                ("search_transactions", {"account": CHECKING, "status": ["unmatched"]}),
                ("search_transactions", {"account": CHECKING, "status": ["upcoming"]}),
                (
                    "search_transactions",
                    {"account": CHECKING, "status": ["pending", "posted", "unmatched"]},
                ),
            ],
        )
        assert {row["id"] for row in unmatched["items"]} == {actual, to_wallet}
        assert unmatched["total"] == 2
        assert {row["id"] for row in upcoming["items"]} == {ahead}
        assert {row["id"] for row in everything["items"]} == {actual, to_wallet}
