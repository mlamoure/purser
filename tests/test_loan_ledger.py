"""A loan is a ledger (#815, decision 190).

A loan's balance is its register, as a hand-valued asset's is (decision 113).
A feed-mapped loan follows the lender as property follows its bank: when the
reported balance differs from the register on the fetch's day, one dated
"Balance the lender reported" row for the difference. Entries on the loan are
kept, and the row covers whatever the lender's figure does not agree with, at
every sync. A loan with no feed counts every entry. A loan reconciles like any
account, and a change is undone by its reversal. Synthetic data only.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import db, ledger, reconciliation
from purser.models import ApiToken
from tests.conftest import today
from tests.test_feed import (
    ACCESS_URL,
    FeedHarness,
    _map_typed,
    _param_to_date,
    account_of,
    multi_payload_of,
)
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness

LOAN = "liabilities.home_loan"
CHECKING = "assets.everyday"
NOTE = "Balance the lender reported"


def _loan_payload(balance: str, rows: list[dict[str, Any]] | None = None) -> dict:
    return multi_payload_of([account_of(rows or [], account_id="LOAN-1", balance=balance)])


def _balance(client: TestClient, ref: str, days_ago: int | None = None) -> Decimal:
    listed = {
        a["path"]: a for a in client.get("/accounts", params={"include_balances": True}).json()
    }
    if days_ago is None:
        return Decimal(listed[ref]["balance"])
    on = (today() - timedelta(days=days_ago)).isoformat()
    resp = client.get(f"/accounts/{listed[ref]['id']}/balance", params={"as_of": on})
    assert resp.status_code == 200, resp.text
    return Decimal(resp.json()["balance"])


def _rows(client: TestClient, ref: str) -> list[dict[str, Any]]:
    return client.get(
        "/transactions", params={"account": ref, "status": ["pending", "posted"]}
    ).json()["items"]


def _connect_loan(harness: FeedHarness, balance: str) -> str:
    harness.use_payload(_loan_payload(balance))
    connection = harness.connect()
    _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
    harness.sync(connection)
    return connection


def _checking(client: TestClient) -> None:
    resp = client.post("/accounts", json={"name": "Everyday", "type": "checking", "path": CHECKING})
    assert resp.status_code == 201, resp.text


def _pay(client: TestClient, amount: str, days_ago: int = 0) -> None:
    resp = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": LOAN,
            "amount": amount,
            "date": (today() - timedelta(days=days_ago)).isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text


class TestFeed:
    def test_a_hand_entered_payment_after_the_lenders_figure_counts(
        self, harness: FeedHarness
    ) -> None:
        """#815: the lender's figure no longer hides a payment entered after it."""
        client = harness.client
        _connect_loan(harness, "-200000.00")
        assert _balance(client, LOAN) == Decimal("-200000.00")
        _checking(client)
        _pay(client, "1200.00")
        assert _balance(client, LOAN) == Decimal("-198800.00")
        account = {
            a["path"]: a for a in client.get("/accounts", params={"include_balances": True}).json()
        }[LOAN]
        assert account["balance_method"] == "postings"
        net = Decimal(client.get("/networth").json()["net_worth"])
        assert net == Decimal("-200000.00")  # the payment moved money, not net worth

    def test_a_hand_payment_then_a_sync_follows_the_lender(self, harness: FeedHarness) -> None:
        """The entry is kept; the sync's row brings the balance back to the
        lender's figure, and when the lender moves the register follows."""
        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        _checking(client)
        _pay(client, "1200.00")
        harness.sync(connection)  # the lender still says -200,000.00
        assert _balance(client, LOAN) == Decimal("-200000.00")
        rows = _rows(client, LOAN)
        assert any(r["payee"] != "Loan balance change" for r in rows)  # the payment stays
        reported = sorted(Decimal(r["amount"]) for r in rows if r["description"] == NOTE)
        assert reported == [Decimal("-200000.00"), Decimal("-1200.00")]

        harness.use_payload(_loan_payload("-198950.00"))  # the payment, less interest
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-198950.00")

    def test_after_the_upgrade_one_row_catches_the_register_up(self, harness: FeedHarness) -> None:
        """Migration 0093 lands the register on the last valuation; a row
        dated after it now counts, so the first sync posts one catch-up row
        and the register equals the lender."""
        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        _checking(client)
        _pay(client, "1200.00", days_ago=3)  # dated after the last valuation
        before = len(_rows(client, LOAN))
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-200000.00")
        assert len(_rows(client, LOAN)) == before + 1

    def test_re_importing_the_same_fetch_posts_nothing(self, harness: FeedHarness) -> None:
        from sqlalchemy import select

        from purser import db
        from purser.feed import importer
        from purser.models import RawFetch

        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        before = _rows(client, LOAN)
        # This connection's fetches only: raw_fetches outlive reset_db. Not the
        # check of the bank's account list that mapping made: it holds no
        # transactions and is never imported (#1887).
        with db.get_sessionmaker()() as session:
            mine = select(RawFetch).where(
                RawFetch.connection_id == uuid.UUID(connection), RawFetch.bank_link_check.is_(False)
            )
            for raw in session.execute(mine.order_by(RawFetch.fetched_at)).scalars().all():
                importer.import_fetch(session, raw, window_start=None)
            session.commit()
        assert _balance(client, LOAN) == Decimal("-200000.00")
        assert len(_rows(client, LOAN)) == len(before)

    def test_rows_only_when_the_lender_and_the_register_differ(self, harness: FeedHarness) -> None:
        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        first = _rows(client, LOAN)
        assert len(first) == 1
        assert Decimal(first[0]["amount"]) == Decimal("-200000.00")
        assert first[0]["origin"] == "import"
        assert first[0]["description"] == NOTE

        harness.sync(connection)  # the same balance: nothing new
        assert len(_rows(client, LOAN)) == 1
        assert _balance(client, LOAN) == Decimal("-200000.00")

        harness.use_payload(_loan_payload("-198750.00"))  # paid down
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-198750.00")
        assert len(_rows(client, LOAN)) == 2

        harness.use_payload(_loan_payload("-199100.00"))  # interest added
        harness.sync(connection)
        harness.sync(connection)  # re-running posts nothing new
        assert _balance(client, LOAN) == Decimal("-199100.00")
        amounts = sorted(Decimal(r["amount"]) for r in _rows(client, LOAN))
        assert amounts == [Decimal("-200000.00"), Decimal("-350.00"), Decimal("1250.00")]
        assert {r["description"] for r in _rows(client, LOAN)} == {NOTE}

        # Never spending or income: the other side is the neutral equity account.
        categories = {c["path"] for c in client.get("/categories").json()}
        assert "equity.revaluation" not in categories

    def test_lender_payment_rows_import_and_the_difference_covers_the_rest(
        self, harness: FeedHarness
    ) -> None:
        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        on = int((harness_now() - timedelta(days=1)).timestamp())
        payment = {
            "id": "PAY-1",
            "posted": on,
            "amount": "1500.00",
            "description": "Payment received",
        }
        harness.use_payload(_loan_payload("-198900.00", [payment]))
        harness.sync(connection)
        rows = _rows(client, LOAN)
        assert _balance(client, LOAN) == Decimal("-198900.00")
        by_amount = {Decimal(r["amount"]): r for r in rows}
        assert Decimal("1500.00") in by_amount  # the lender's own row
        assert by_amount[Decimal("-400.00")]["description"] == NOTE  # what it leaves out
        assert len(rows) == 3

    def test_a_payment_row_that_explains_it_all_posts_no_difference(
        self, harness: FeedHarness
    ) -> None:
        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        on = int((harness_now() - timedelta(days=1)).timestamp())
        payment = {"id": "PAY-2", "posted": on, "amount": "1500.00", "description": "Payment"}
        harness.use_payload(_loan_payload("-198500.00", [payment]))
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-198500.00")
        assert len(_rows(client, LOAN)) == 2


@dataclass
class Lender:
    """A lender's bridge that serves only the rows inside the requested
    window (end-date exclusive), so a first sync really is two pages."""

    balance: str
    rows: list[dict[str, Any]] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/claim/TEST123"):
                return httpx.Response(200, text=ACCESS_URL)
            start = _param_to_date(request, "start-date")
            end = _param_to_date(request, "end-date")
            served = [
                row
                for row in self.rows
                if (start is None or _day(row) >= start) and (end is None or _day(row) < end)
            ]
            return httpx.Response(200, json=_loan_payload(self.balance, served))

        return httpx.MockTransport(handler)


def _day(row: dict[str, Any]) -> date:
    return datetime.fromtimestamp(int(row["posted"])).date()


def _lender_row(days_ago: int, amount: str) -> dict[str, Any]:
    return {
        "id": f"L-{days_ago}-{amount}",
        "posted": int((harness_now() - timedelta(days=days_ago)).timestamp()),
        "amount": amount,
        "description": "Payment received",
    }


class TestPagedAndLagging:
    """A paged sync, a late row and a backfill all end on the lender's
    figure: the row covers whatever it does not agree with."""

    @pytest.fixture(autouse=True)
    def _paged(self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch) -> None:
        from purser.feed import service

        # The production reach: a first sync is two pages (#490). After the
        # harness, which keeps it to one page for its static mocks.
        monkeypatch.setattr(service, "FIRST_SYNC_DAYS", 88)

    def _lender(self) -> Lender:
        return Lender("-198000.00", [_lender_row(80, "1000.00"), _lender_row(3, "1000.00")])

    def test_a_paged_first_sync_lands_on_the_lender(self, harness: FeedHarness) -> None:
        lender = self._lender()
        harness.use_transport(lender.transport())
        connection = harness.connect()
        _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
        result = harness.sync(connection)
        assert result["gap_windows"] == 1
        assert _balance(harness.client, LOAN) == Decimal("-198000.00")

    def test_mapping_after_a_paged_first_sync_lands_on_the_lender(
        self, harness: FeedHarness
    ) -> None:
        lender = self._lender()
        harness.use_transport(lender.transport())
        connection = harness.connect()
        harness.sync(connection)  # not mapped yet
        _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
        assert _balance(harness.client, LOAN) == Decimal("-198000.00")

    def test_a_row_a_sync_late_is_not_counted_twice(self, harness: FeedHarness) -> None:
        """The lender's figure already includes a payment whose row comes a
        sync later: that sync's row takes it back out."""
        lender = Lender("-198000.00")
        harness.use_transport(lender.transport())
        connection = harness.connect()
        _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal("-198000.00")
        lender.rows = [_lender_row(1, "1000.00")]
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal("-198000.00")
        harness.sync(connection)  # nothing new: nothing posted
        assert len(_rows(harness.client, LOAN)) == 3

    def test_a_backfill_of_older_lender_rows_lands_on_the_lender(
        self, harness: FeedHarness
    ) -> None:
        lender = Lender("-198000.00", [_lender_row(150, "500.00"), _lender_row(10, "1000.00")])
        harness.use_transport(lender.transport())
        connection = harness.connect()
        _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal("-198000.00")
        harness.backfill(connection, windows=3)
        assert any(Decimal(r["amount"]) == Decimal("500.00") for r in _rows(harness.client, LOAN))
        assert _balance(harness.client, LOAN) == Decimal("-198000.00")


class TestAfterTheSyncsOwnSteps:
    """The row is worked out after the import's own passes; what the
    matching after a sync changes is healed by the next sync."""

    def _lender_with_payment(self, harness: FeedHarness) -> tuple[Lender, str]:
        lender = Lender("-200000.00")
        harness.use_transport(lender.transport())
        connection = harness.connect()
        _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
        harness.sync(connection)
        return lender, connection

    def test_the_lenders_copy_of_a_hand_transfer_is_not_counted_twice(
        self, harness: FeedHarness
    ) -> None:
        lender, connection = self._lender_with_payment(harness)
        _checking(harness.client)
        _pay(harness.client, "1200.00")
        # The lender's own row for that payment, and its new figure, in one
        # sync: the transfer pass absorbs the row into the hand transfer.
        lender.balance, lender.rows = "-198800.00", [_lender_row(0, "1200.00")]
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal("-198800.00")
        reported = [r for r in _rows(harness.client, LOAN) if r["description"] == NOTE]
        assert len(reported) == 1  # the first report only

    def test_the_same_with_the_lenders_figure_a_sync_behind(self, harness: FeedHarness) -> None:
        """The register follows the lender's figure at each sync."""
        lender, connection = self._lender_with_payment(harness)
        _checking(harness.client)
        _pay(harness.client, "1200.00")
        lender.rows = [_lender_row(0, "1200.00")]  # its row, figure not yet moved
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal("-200000.00")  # what it says
        lender.balance = "-198800.00"
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal("-198800.00")

    def test_an_edit_during_sync_keeps_the_pending_loan_payment(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, connection = self._lender_with_payment(harness)
        client = harness.client
        category = client.post(
            "/categories",
            json={"name": "Loan payment", "type": "category_expense", "path": "expenses.loan_pay"},
        )
        assert category.status_code == 201, category.text
        payment = client.post(
            "/transactions",
            json={
                "account": LOAN,
                "category": "expenses.loan_pay",
                "amount": "1200.00",
                "date": today().isoformat(),
                "status": "pending",
            },
        )
        assert payment.status_code == 201, payment.text
        assert _balance(client, LOAN) == Decimal("-198800.00")
        read_balance = reconciliation.ledger_balance
        observed = []

        def edit_after_read(
            session: Session, account_id: uuid.UUID, as_of: date, basis: str
        ) -> Decimal:
            balance = read_balance(session, account_id, as_of, basis)
            with db.get_sessionmaker().begin() as edit:
                edit.execute(text("SET LOCAL lock_timeout = '3s'"))
                token = edit.scalars(select(ApiToken).where(ApiToken.kind == "session")).first()
                assert token is not None
                ledger.update_transaction(
                    edit,
                    tx_id=uuid.UUID(payment.json()["id"]),
                    token=token,
                    amount=Decimal("1300.00"),
                )
            observed.append(balance)
            return balance

        monkeypatch.setattr(reconciliation, "ledger_balance", edit_after_read)
        harness.sync(connection)
        assert observed == [Decimal("-198800.00")]
        # The lender still says -200,000.00: the row for the 1,200.00 it read,
        # and the edit is kept for the next report to compare.
        assert _balance(client, LOAN) == Decimal("-199900.00")
        reported = [r["amount"] for r in _rows(client, LOAN) if r["description"] == NOTE]
        assert sorted(map(Decimal, reported)) == [Decimal("-200000.00"), Decimal("-1200.00")]
        assert client.get(f"/transactions/{payment.json()['id']}").json()["amount"] == "1300.0000"

    @pytest.mark.parametrize("entered", ["hand_entry", "schedule"])
    def test_a_payment_the_matcher_settles_against_the_lenders_row(
        self, harness: FeedHarness, entered: str
    ) -> None:
        """A plain hand entry, or a scheduled bill's occurrence, on the loan
        that matching settles against the lender's own row, inside the import
        when the balance already counts it (decision 469). The row takes the
        entry's category: the loan default for the
        lender's payment row is automation's, never a person's (decision
        403)."""
        from purser import matching

        lender, connection = self._lender_with_payment(harness)
        client = harness.client
        client.post(
            "/categories",
            json={"name": "Loan payment", "type": "category_expense", "path": "expenses.loan_pay"},
        )
        if entered == "hand_entry":
            resp = client.post(
                "/transactions",
                json={
                    "account": LOAN,
                    "category": "expenses.loan_pay",
                    "amount": "1200.00",
                    "date": today().isoformat(),
                    "payee": "Payment received",
                    "status": "expected",
                },
            )
            assert resp.status_code == 201, resp.text
            expected_id = resp.json()["id"]
        else:
            resp = client.post(
                "/schedules",
                json={
                    "name": "Payment received",
                    "account": LOAN,
                    "category": "expenses.loan_pay",
                    "rrule": f"FREQ=MONTHLY;BYMONTHDAY={today().day}",
                    "dtstart": today().isoformat(),
                    "amount": "1200.00",
                },
            )
            assert resp.status_code == 201, resp.text
            (instance,) = [
                i
                for i in client.get(f"/schedules/{resp.json()['id']}").json()["instances"]
                if i["date"] == today().isoformat()
            ]
            expected_id = instance["transaction_id"]
        lender.balance, lender.rows = "-198800.00", [_lender_row(0, "1200.00")]
        harness.sync(connection)
        matching.run_matching_job()  # as the scheduled sync runs it, right after
        settled = client.get(f"/transactions/{expected_id}").json()
        assert settled["status"] == "posted", settled
        assert settled["category_path"] == "expenses.loan_pay", settled
        assert _balance(client, LOAN) == Decimal("-198800.00")

    def test_a_split_line_lands_on_the_lender_at_every_sync(self, harness: FeedHarness) -> None:
        """A principal line waiting for the lender's own row counts like any
        entry (decision 390): the register equals the lender's figure at
        every sync, and the row, when it comes, settles the line."""
        client = harness.client
        bank = TwoAccounts("-200000.00")
        harness.use_transport(bank.transport())
        connection = harness.connect()
        _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
        _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
        harness.sync(connection)
        resp = client.post(
            "/categories",
            json={"name": "Interest", "type": "category_expense", "path": "expenses.interest"},
        )
        assert resp.status_code == 201, resp.text
        resp = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "category": "expenses.interest",
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "payee": "MORTGAGE CO",
                "amount": "-1200.00",
                "lines": [
                    {"category": f"[{LOAN}]", "amount": "-800.00", "memo": "Principal"},
                    {"category": "expenses.interest", "amount": "-400.00"},
                ],
            },
        )
        assert resp.status_code == 201, resp.text
        bank.balance = "-199200.00"
        bank.checking = [_lender_row(0, "-1200.00") | {"description": "MORTGAGE CO"}]
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-199200.00")
        harness.sync(connection)  # no lender receipt yet
        assert _balance(client, LOAN) == Decimal("-199200.00")
        bank.loan = [_lender_row(0, "800.00")]
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-199200.00")
        reported = [r for r in _rows(client, LOAN) if r["description"] == NOTE]
        assert len(reported) == 1  # the opening only

    def test_a_corrected_file_payment_lands_on_the_lender(self, harness: FeedHarness) -> None:
        """Lines from editing a file-imported payment count like any entry
        (decision 390): the sync lands on the lender's figure, and nothing on
        the loan waits for the lender's row (decision 406)."""
        client = harness.client
        connection = _connect_loan(harness, "-200000.00")
        _checking(client)
        payment_day = today() - timedelta(days=20)
        imported = client.post(
            "/import/qif",
            json={
                "content": (
                    "!Account\nNFile Checking\nTBank\n^\n!Type:Bank\n"
                    f"D{payment_day:%m/%d/%Y}\nT-1200.00\nCX\nPExample Loan Payment\n^\n"
                ),
                "account_map": {"File Checking": CHECKING},
            },
        )
        assert imported.status_code == 200, imported.text
        (payment,) = _rows(client, CHECKING)
        split = client.put(
            f"/transactions/{payment['id']}/split",
            json={
                "lines": [
                    {"category": f"[{LOAN}]", "amount": "-400.00"},
                    {"category": f"[{LOAN}]", "amount": "-600.00"},
                    {"category": "expenses.uncategorized", "amount": "-200.00"},
                ]
            },
        )
        assert split.status_code == 200, split.text
        assert _balance(client, LOAN) == Decimal("-199000.00")
        harness.use_payload(_loan_payload("-199000.00"))
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-199000.00")

        # Nothing on a loan waits for the lender (decision 406, amending 306):
        # no Keep listing, no Unmatched row, and a later sync posts nothing.
        assert client.get("/merges", params={"account": LOAN}).json() == []
        unmatched = client.get("/transactions", params={"account": LOAN, "status": "unmatched"})
        assert unmatched.json()["items"] == []
        assert all(row["split_entry"] != "waiting" for row in _rows(client, LOAN))
        assert "follows_balance" in {row["split_entry"] for row in _rows(client, LOAN)}
        before = _rows(client, LOAN)
        harness.sync(connection)
        assert _balance(client, LOAN) == Decimal("-199000.00")
        assert _rows(client, LOAN) == before


class TestWithoutAFeed:
    def test_every_entry_counts_and_nothing_offsets_it(
        self, admin_client: TestClient, loan: str
    ) -> None:
        admin_client.post(
            "/accounts", json={"name": "Everyday", "type": "checking", "path": CHECKING}
        )
        admin_client.post(
            f"/accounts/{loan}/value-changes",
            json={"as_of": (today() - timedelta(days=30)).isoformat(), "amount": "-9000.00"},
        )
        _pay(admin_client, "300.00", days_ago=2)
        admin_client.post(
            f"/accounts/{loan}/value-changes",
            json={"as_of": today().isoformat(), "amount": "-45.00", "note": "Interest"},
        )
        assert _balance(admin_client, LOAN) == Decimal("-8745.00")
        assert not [r for r in _rows(admin_client, LOAN) if r["description"] == NOTE]


@dataclass
class TwoAccounts:
    """A bridge with a checking account and a loan on one connection."""

    balance: str
    checking: list[dict[str, Any]] = field(default_factory=list)
    loan: list[dict[str, Any]] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/claim/TEST123"):
                return httpx.Response(200, text=ACCESS_URL)
            return httpx.Response(
                200,
                json=multi_payload_of(
                    [
                        account_of(self.checking, account_id="CHK-1", balance="5000.00"),
                        account_of(self.loan, account_id="LOAN-1", balance=self.balance),
                    ]
                ),
            )

        return httpx.MockTransport(handler)


def harness_now() -> Any:
    from tests.conftest import now

    return now()


@pytest.fixture
def loan(admin_client: TestClient) -> str:
    resp = admin_client.post("/accounts", json={"name": "Car Loan", "type": "loan", "path": LOAN})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


class TestByHand:
    def test_a_signed_change_moves_the_loan_both_ways(
        self, admin_client: TestClient, loan: str
    ) -> None:
        on = (today() - timedelta(days=10)).isoformat()
        drawn = admin_client.post(
            f"/accounts/{loan}/value-changes", json={"as_of": on, "amount": "-15000.00"}
        )
        assert drawn.status_code == 201, drawn.text
        assert Decimal(drawn.json()["balance"]) == Decimal("-15000.00")
        paid = admin_client.post(
            f"/accounts/{loan}/value-changes",
            json={"as_of": today().isoformat(), "amount": "300.00", "note": "Extra payment"},
        )
        assert paid.status_code == 201, paid.text
        assert _balance(admin_client, LOAN) == Decimal("-14700.00")
        assert _balance(admin_client, LOAN, days_ago=5) == Decimal("-15000.00")

        undone = admin_client.post(f"/value-changes/{paid.json()['transaction_id']}/reverse")
        assert undone.status_code in (200, 201), undone.text
        assert _balance(admin_client, LOAN) == Decimal("-15000.00")

    def test_a_loan_reconciles_to_the_lenders_statement(
        self, admin_client: TestClient, loan: str
    ) -> None:
        admin_client.post(
            f"/accounts/{loan}/value-changes",
            json={"as_of": (today() - timedelta(days=40)).isoformat(), "amount": "-15000.00"},
        )
        # As the statement prints it: owed is positive.
        resp = admin_client.post(
            f"/accounts/{loan}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": "15060.25"},
        )
        assert resp.status_code in (200, 201), resp.text
        body = resp.json()
        assert body["category"] == "equity.revaluation"
        assert Decimal(body["adjustment"]) == Decimal("-60.25")
        assert _balance(admin_client, LOAN) == Decimal("-15060.25")
        # It needs no review: Purser's own entry, as an asset's is.
        attention = admin_client.get("/transactions", params={"account": LOAN}).json()["items"]
        assert all(r["value_change"] for r in attention)

    def test_money_put_in_is_an_asset_word_and_refused_on_a_loan(
        self, admin_client: TestClient, loan: str
    ) -> None:
        resp = admin_client.post(
            f"/accounts/{loan}/value-changes",
            json={"as_of": today().isoformat(), "amount": "-100.00", "kind": "capital"},
        )
        assert resp.status_code == 422
        assert "hand-valued assets" in resp.json()["detail"]
        assert _rows(admin_client, LOAN) == []

    def test_closing_a_loan_posts_its_leftover_like_an_asset(
        self, admin_client: TestClient, loan: str
    ) -> None:
        """Decision 190: the leftover goes to equity.revaluation, no
        category asked, and the loan closes at zero."""
        admin_client.post(
            f"/accounts/{loan}/value-changes",
            json={"as_of": (today() - timedelta(days=3)).isoformat(), "amount": "-250.00"},
        )
        resp = admin_client.post(f"/accounts/{loan}/close", json={})
        assert resp.status_code == 200, resp.text
        assert Decimal(admin_client.get(f"/accounts/{loan}").json()["balance"]) == 0
        rows = _rows(admin_client, LOAN)
        assert all(r["value_change"] for r in rows)
        assert sorted(Decimal(r["amount"]) for r in rows) == [Decimal("-250.00"), Decimal("250.00")]

    def test_valuations_are_gone(self, admin_client: TestClient, loan: str) -> None:
        resp = admin_client.post(
            f"/accounts/{loan}/valuations",
            json={"as_of": today().isoformat(), "value": "-1.00"},
        )
        assert resp.status_code in (404, 405)
