"""Late bills get their actions where they are listed (issue #1188, DESIGN
decision 231, `purser.expected`).

A late expected row is a Late bill or, when it was recorded after the fact,
an Unmatched entry. From the list a person finds the bank row that paid it
and links it, marks it paid where no bank feeds the account, moves its date,
skips or cancels it, or asks to be reminded tomorrow. Every action locks the
row first, and a request for a row that is no longer open changes nothing
and says what settled it (409).

Synthetic data only; dates from the pinned clock (#533); money is Decimal.
"""

import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text

import purser.db
from purser import attention, expected, matching
from purser.models import Account, ApiToken, AuditLog, Connection, Match, Transaction
from tests.conftest import PinnedClock, today
from tests.revision_rows import live_revision_id
from tests.test_matching import _imported

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
WALLET = "assets.wallet"
ENVELOPE = "assets.envelope"
UTILITIES = "expenses.utilities"
SALARY = "income.salary"
FED = (CHECKING, SAVINGS)


def _ok(resp: Any, status: int = 200) -> Any:
    assert resp.status_code == status, resp.text
    return resp.json()


@pytest.fixture
def seeded(admin_client: TestClient, migrated_engine: Engine) -> TestClient:
    """Checking and savings have a bank feed; the wallet and the envelope
    have none."""
    # A connection an earlier test left needing a sign-in is not this
    # file's subject (connections survive the reset).
    with migrated_engine.begin() as conn:
        conn.execute(text("UPDATE connections SET status = 'disabled'"))
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Wallet", "cash", WALLET),
        ("Envelope", "cash", ENVELOPE),
    ):
        _ok(admin_client.post("/accounts", json={"name": name, "type": type_, "path": path}), 201)
    for name, type_, path in (
        ("Utilities", "category_expense", UTILITIES),
        ("Salary", "category_income", SALARY),
    ):
        _ok(
            admin_client.post("/categories", json={"name": name, "type": type_, "path": path}),
            201,
        )
    with purser.db.get_sessionmaker().begin() as session:
        connection = Connection(provider="simplefin", status="disabled")
        session.add(connection)
        session.flush()
        for path in FED:
            account = session.execute(select(Account).where(Account.path == path)).scalar_one()
            account.connection_id = connection.id
    return admin_client


def _back(clock: PinnedClock, days: int) -> datetime:
    """Move the clock ``days`` back and return the instant to restore."""
    real = clock.instant
    clock.set(real - timedelta(days=days))
    return real


def _monthly(
    c: TestClient,
    clock: PinnedClock,
    *,
    late_days: int = 4,
    account: str = CHECKING,
    amount: str = "-80.00",
    payee: str = "City Power",
    category: str | None = UTILITIES,
    counterparty: str | None = None,
    **criteria: Any,
) -> dict[str, Any]:
    """A monthly schedule whose first occurrence is ``late_days`` ago: made
    two days before that (materialization starts the day a schedule is
    made). Returns the schedule with its late instance's id as ``late``."""
    due = today() - timedelta(days=late_days)
    real = _back(clock, late_days + 2)
    body: dict[str, Any] = {
        "account": account,
        "rrule": "FREQ=MONTHLY",
        "autopost_policy": "wait_for_match",
        "dtstart": due.isoformat(),
        "amount": amount,
        **criteria,
    }
    if counterparty is not None:
        body["counterparty_account"] = counterparty
    else:
        body["payee"] = payee
        body["category"] = category
    schedule = _ok(c.post("/schedules", json=body), 201)
    clock.set(real)
    instances = _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
    late = next(i for i in instances if i["date"] == due.isoformat())
    return {**schedule, "late": late["transaction_id"], "due": due, "instances": instances}


def _once(
    c: TestClient, *, late_days: int = 3, account: str = CHECKING, amount: str = "-55.00"
) -> str:
    """A one-time schedule's occurrence ``late_days`` ago."""
    schedule = _ok(
        c.post(
            "/schedules",
            json={
                "account": account,
                "category": UTILITIES,
                "once": True,
                "autopost_policy": "wait_for_match",
                "dtstart": (today() - timedelta(days=late_days)).isoformat(),
                "amount": amount,
                "payee": "Chimney Sweep",
            },
        ),
        201,
    )
    (instance,) = _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
    return str(instance["transaction_id"])


def _entry(
    c: TestClient,
    *,
    days_ago: int,
    account: str = CHECKING,
    amount: str = "-23.40",
    payee: str = "Corner Hardware",
    category: str = UTILITIES,
) -> str:
    """A hand entry dated ``days_ago``, entered now: recorded after the fact."""
    return str(
        _ok(
            c.post(
                "/transactions",
                json={
                    "account": account,
                    "category": category,
                    "amount": amount,
                    "date": (today() - timedelta(days=days_ago)).isoformat(),
                    "payee": payee,
                    "status": "expected",
                },
            ),
            201,
        )["id"]
    )


def _planned(c: TestClient, clock: PinnedClock, *, late_days: int = 2, **kwargs: Any) -> str:
    """A one-off a person planned ahead: entered three days before its date,
    which is then ``late_days`` ago. ``created_at`` is Postgres ``now()``,
    not the pinned clock, so the clock moves forward past it: call this
    before anything else is seeded."""
    tx_id = _entry(c, days_ago=-3, **kwargs)
    clock.advance(timedelta(days=3 + late_days))
    return tx_id


def _pending_transfer(c: TestClient, from_account: str, to_account: str, *, days_ago: int) -> str:
    """A transfer a person recorded as pending."""
    return str(
        _ok(
            c.post(
                "/transactions/transfer",
                json={
                    "from_account": from_account,
                    "to_account": to_account,
                    "amount": "60.00",
                    "date": (today() - timedelta(days=days_ago)).isoformat(),
                    "status": "pending",
                },
            ),
            201,
        )["id"]
    )


def _unmatched(c: TestClient) -> dict[str, dict[str, Any]]:
    rows = _ok(c.get("/matching/unmatched", params={"direction": "expected"}))
    return {r["transaction_id"]: r for r in rows}


def _counts(c: TestClient) -> dict[str, int]:
    types = _ok(c.get("/attention/summary"))["types"]
    return {t["key"]: t["count"] for t in types}


def _row(tx_id: str) -> Transaction:
    with purser.db.get_sessionmaker()() as session:
        tx = matching._load_tx(session, uuid.UUID(tx_id))
        session.expunge_all()
        return tx


def _balance(c: TestClient, path: str) -> Decimal:
    accounts = _ok(c.get("/accounts", params={"include_balances": "true"}))
    return Decimal(next(a["balance"] for a in accounts if a["path"] == path))


def _current(bank_id: str) -> str:
    """The row that stands for a bank line now: settling a bill gives the
    bank row the bill's category, which corrects a posted row."""
    from purser import lineage

    with purser.db.get_sessionmaker()() as session:
        found = lineage.current_rows(session, [uuid.UUID(bank_id)])
        return str(found.get(uuid.UUID(bank_id), bank_id))


# ---------------------------------------------------------------------------
# What is listed where
# ---------------------------------------------------------------------------


class TestListedWhere:
    def test_an_entry_recorded_after_the_fact_is_an_unmatched_entry_not_a_bill(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        planned = _planned(c, pinned_clock)
        bill = _monthly(c, pinned_clock)["late"]
        waiting = _entry(c, days_ago=8)

        rows = _unmatched(c)
        assert rows[bill]["attention"] == "late_bill"
        assert rows[planned]["attention"] == "late_bill"
        assert rows[waiting]["attention"] == "unmatched_entry"

        counts = _counts(c)
        assert counts["late_bills"] == 2
        assert counts["unmatched_entries"] == 1
        summary = _ok(c.get("/attention/summary"))
        # Both are problems and both count, so the total is what it was.
        assert summary["counted"] == 3

        with purser.db.get_sessionmaker()() as session:
            picture = attention.picture(session)
            by_key = {g["key"]: g for g in picture["groups"]}
            assert [i["id"] for i in by_key["late_bills"]["items"]] == [bill, planned]
            assert [i["id"] for i in by_key["unmatched_entries"]["items"]] == [waiting]
            # The count queries agree with the lists.
            assert matching.late_expected_count(session) == 2
            assert matching.late_expected_count(session, entries=True) == 1

    @pytest.mark.parametrize("accounts", [(CHECKING, SAVINGS), (CHECKING, WALLET)])
    def test_a_pending_transfer_does_not_enter_the_old_unmatched_entry_list(
        self, seeded: TestClient, accounts: tuple[str, str]
    ) -> None:
        """The legacy late-bills report continues to read recorded transfers."""
        for days in (1, 0):
            identifier = _pending_transfer(seeded, *accounts, days_ago=days)
            row = _unmatched(seeded)[identifier]
            assert (row["late"], row["attention"]) == (False, None)
            detail = _ok(seeded.get(f"/expected/{identifier}"))
            assert (detail["open"], detail["can_match"]) == (True, True)
            assert (detail["attention"], detail["resolution"]) == (None, None)
        counts = _counts(seeded)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (0, 0)
        assert _ok(seeded.get("/attention/summary"))["counted"] == 0

    def test_what_a_person_entered_where_no_bank_row_can_come_is_never_late(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """No feed sends a row for it, so the entry is the record (decision
        461): entered after the fact or ahead of its date, a transfer between
        two such accounts, a split, ticked or not. A schedule's payment
        nobody made is late on any account. A feed brings the rule back."""
        from purser import webhooks

        c = seeded
        ahead = _planned(c, pinned_clock, account=WALLET)
        after = _entry(c, days_ago=30, account=WALLET)
        ticked = _entry(c, days_ago=31, account=WALLET)
        _ok(c.put(f"/transactions/{ticked}/cleared", json={"cleared": True}))
        transfer = _pending_transfer(c, WALLET, ENVELOPE, days_ago=30)
        planned_transfer = _ok(
            c.post(
                "/transactions/transfer",
                json={
                    "from_account": WALLET,
                    "to_account": ENVELOPE,
                    "amount": "11.00",
                    "date": (today() - timedelta(days=30)).isoformat(),
                    "status": "expected",
                },
            ),
            201,
        )["id"]
        split = _entry(c, days_ago=32, account=WALLET)
        lines = [
            {"category": UTILITIES, "amount": "-10.00"},
            {"category": f"[{SAVINGS}]", "amount": "-13.40"},
        ]
        _ok(c.put(f"/transactions/{split}/split", json={"lines": lines}))
        bill = _monthly(c, pinned_clock, account=WALLET)["late"]
        never = {after, ticked, transfer, planned_transfer, split, ahead}

        rows = _unmatched(c)
        assert never <= rows.keys()  # still open, so still in the report
        assert {(rows[i]["late"], rows[i]["attention"]) for i in never} == {(False, None)}
        assert (rows[bill]["late"], rows[bill]["attention"]) == (True, "late_bill")
        for tx_id in never:
            detail = _ok(c.get(f"/expected/{tx_id}"))
            assert (detail["late"], detail["attention"]) == (False, None)
        counts = _counts(c)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (1, 0)
        with purser.db.get_sessionmaker().begin() as session:
            (group,) = attention.picture(session)["groups"]
            assert [i["id"] for i in group["items"]] == [bill]
            assert matching.late_expected_count(session) == 1
            assert matching.late_expected_count(session, entries=True) == 0
            assert webhooks.emit_late_bills(session) == 1
        # It can still be marked paid from its row.
        _ok(c.post(f"/expected/{after}/settle", json={}))

        with purser.db.get_sessionmaker().begin() as session:
            connection = Connection(provider="simplefin", status="disabled")
            session.add(connection)
            session.flush()
            wallet = session.scalars(select(Account).where(Account.path == WALLET)).one()
            wallet.connection_id = connection.id
        rows = _unmatched(c)
        assert {i for i in never - {after, transfer} if rows[i]["late"]} == never - {
            after,
            transfer,
        }
        assert rows[ticked]["attention"] == "unmatched_entry"
        assert (rows[transfer]["late"], rows[transfer]["attention"]) == (False, None)
        assert rows[ahead]["attention"] == "late_bill"

    def test_a_pending_transfer_proposal_is_still_in_the_report(
        self, seeded: TestClient, migrated_engine: Engine
    ) -> None:
        c = seeded
        late = _pending_transfer(c, CHECKING, SAVINGS, days_ago=2)
        sides = {
            "outgoing_id": _imported(
                c, migrated_engine, CHECKING, "-60.00", today() - timedelta(days=1), payee="OUT"
            ),
            "incoming_id": _imported(
                c, migrated_engine, SAVINGS, "60.00", today() - timedelta(days=1), payee="IN"
            ),
        }
        _ok(c.post("/matching/confirm-transfer", json=sides))
        _ok(c.put("/config", json={"auto_match": "recommend"}))
        assert _counts(c)["unmatched_entries"] == 0
        _ok(c.post("/matching/run"))
        row = _unmatched(c)[late]
        assert (row["has_proposed_match"], row["attention"]) == (True, None)
        assert _counts(c)["unmatched_entries"] == 0

    def test_a_pending_transfer_no_bank_feeds_is_marked_paid(self, seeded: TestClient) -> None:
        c = seeded
        late = _pending_transfer(c, WALLET, ENVELOPE, days_ago=3)
        paid = (today() - timedelta(days=2)).isoformat()
        out = _ok(c.post(f"/expected/{late}/settle", json={"amount": "-55.00", "date": paid}))
        assert out["status"] == "posted"
        assert (_balance(c, WALLET), _balance(c, ENVELOPE)) == (Decimal("-55"), Decimal("55"))
        assert _counts(c)["unmatched_entries"] == 0

    def test_an_entry_inside_its_wait_is_listed_nowhere(self, seeded: TestClient) -> None:
        recent = _entry(seeded, days_ago=3)
        row = _unmatched(seeded)[recent]
        assert (row["late"], row["attention"]) == (False, None)
        counts = _counts(seeded)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (0, 0)

    def test_the_counts_follow_the_account(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        _monthly(c, pinned_clock)
        _entry(c, days_ago=9, account=SAVINGS)
        _entry(c, days_ago=9, account=WALLET)  # no feed: never listed
        by_account = {
            path: {
                t["key"]: t["count"]
                for t in _ok(c.get("/attention/summary", params={"account": path}))["types"]
            }
            for path in (CHECKING, SAVINGS, WALLET)
        }
        assert (
            by_account[CHECKING]["late_bills"],
            by_account[CHECKING]["unmatched_entries"],
        ) == (1, 0)
        assert (
            by_account[SAVINGS]["late_bills"],
            by_account[SAVINGS]["unmatched_entries"],
        ) == (0, 1)
        assert (by_account[WALLET]["late_bills"], by_account[WALLET]["unmatched_entries"]) == (
            0,
            0,
        )

    def test_the_first_action_follows_the_account_and_the_flow(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        fed_bill = _monthly(c, pinned_clock)["late"]
        fed_income = _monthly(
            c, pinned_clock, amount="2500.00", payee="Example Employer", category=SALARY
        )["late"]
        fed_transfer = _monthly(
            c, pinned_clock, amount="-300.00", counterparty=SAVINGS, late_days=5
        )["late"]
        cash_bill = _once(c, account=WALLET)
        cash_income = _monthly(
            c,
            pinned_clock,
            account=WALLET,
            amount="40.00",
            payee="Yard Sale",
            category=SALARY,
        )["late"]
        cash_transfer = _monthly(
            c, pinned_clock, account=WALLET, amount="-20.00", counterparty=ENVELOPE
        )["late"]
        fed_entry = _entry(c, days_ago=9)
        cash_entry = _entry(c, days_ago=9, account=WALLET)

        rows = _unmatched(c)
        assert (rows[fed_bill]["flow"], rows[fed_bill]["connected"]) == ("payment", True)
        assert (rows[fed_income]["flow"], rows[fed_income]["connected"]) == ("income", True)
        assert (rows[fed_transfer]["flow"], rows[fed_transfer]["connected"]) == ("transfer", True)
        assert (rows[cash_bill]["flow"], rows[cash_bill]["connected"]) == ("payment", False)
        assert rows[cash_bill]["one_time"] is True
        assert rows[fed_bill]["one_time"] is False

        with purser.db.get_sessionmaker()() as session:
            picture = attention.picture(session)
        actions = {
            i["id"]: [(a["label"], a["tool"], a.get("needs")) for a in i["actions"]]
            for g in picture["groups"]
            if g["key"] in ("late_bills", "unmatched_entries")
            for i in g["items"]
        }
        rest = [
            ("Change expected date", "reschedule_expected", ["date"]),
            ("Skip this payment", "skip_instance", None),
            ("Remind me tomorrow", "remind_tomorrow", None),
        ]
        assert actions[fed_bill] == [("Find payment", "match", ["posted_id"]), *rest]
        assert actions[fed_income][0] == ("Find deposit", "match", ["posted_id"])
        assert actions[fed_transfer][0] == ("Find transfer", "match", ["posted_id"])
        assert actions[cash_bill] == [
            ("Mark paid", "settle_expected", ["amount", "date"]),
            ("Change expected date", "reschedule_expected", ["date"]),
            ("Cancel planned payment", "skip_instance", None),
            ("Remind me tomorrow", "remind_tomorrow", None),
        ]
        assert actions[cash_income][0] == ("Mark received", "settle_expected", ["amount", "date"])
        assert actions[cash_transfer][0] == (
            "Record transfer",
            "settle_expected",
            ["amount", "date"],
        )
        # An entry: one action; Edit entry is the register's form.
        assert actions[fed_entry] == [("Find transaction", "match", ["posted_id"])]
        assert cash_entry not in actions  # no bank row can come for it
        # Every label is one of the fixed set.
        assert {label for acts in actions.values() for label, _, _ in acts} <= attention.LABELS

    def test_a_planned_one_off_by_hand_is_cancelled_with_the_void_tool(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        planned = _planned(seeded, pinned_clock)
        assert _unmatched(seeded)[planned]["one_time"] is True
        with purser.db.get_sessionmaker()() as session:
            (group,) = attention.picture(session, kind="late_bills")["groups"]
        (item,) = group["items"]
        assert item["id"] == planned
        assert [(a["label"], a["tool"]) for a in item["actions"]][2] == (
            "Cancel planned payment",
            "void_transaction",
        )


# ---------------------------------------------------------------------------
# An occurrence its schedule entered that no bank row confirms (#1453)
# ---------------------------------------------------------------------------


def _entered(
    c: TestClient,
    clock: PinnedClock,
    *,
    days_ago: int,
    account: str = CHECKING,
    amount: str = "-64.00",
    payee: str = "Example Landscaping",
) -> str:
    """A monthly schedule with automatic entry (the default) made on the
    day its first occurrence was due, ``days_ago``: the schedule entered
    the occurrence that day (pending, waiting for its bank row)."""
    real = _back(clock, days_ago)
    schedule = _ok(
        c.post(
            "/schedules",
            json={
                "account": account,
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": amount,
                "payee": payee,
                "category": UTILITIES,
            },
        ),
        201,
    )
    due = today().isoformat()
    clock.set(real)
    instances = _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
    entered = next(i["transaction_id"] for i in instances if i["date"] == due)
    row = _row(entered)
    assert row.status == "pending" and row.entry_terms is not None
    return str(entered)


class TestEnteredOccurrences:
    def test_one_no_bank_row_confirms_is_an_unmatched_entry_until_its_row_comes(
        self, seeded: TestClient, pinned_clock: PinnedClock, migrated_engine: Engine
    ) -> None:
        """The issue's acceptance: entered on its date, no bank row, the
        ledger day past the entry match window plus 2 days: one counted
        problem; the bank row arriving removes it."""
        c = seeded
        entered = _entered(c, pinned_clock, days_ago=10)

        row = _unmatched(c)[entered]
        assert row["attention"] == "unmatched_entry"
        counts = _counts(c)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (0, 1)
        assert _ok(c.get("/attention/summary"))["counted"] == 1
        assert _ok(c.get(f"/expected/{entered}"))["attention"] == "unmatched_entry"
        with purser.db.get_sessionmaker()() as session:
            picture = attention.picture(session)
            (group,) = [g for g in picture["groups"] if g["key"] == "unmatched_entries"]
            (item,) = group["items"]
            assert (item["id"], item["payee"]) == (entered, "Example Landscaping")
            assert Decimal(item["amount"]) == Decimal("-64.00")
            assert [(a["label"], a["tool"], a.get("needs")) for a in item["actions"]] == [
                ("Find transaction", "match", ["posted_id"])
            ]
            # The count agrees with the list, per account too.
            checking, savings = (
                session.execute(select(Account.id).where(Account.path == path)).scalar_one()
                for path in (CHECKING, SAVINGS)
            )
            assert matching.late_expected_count(session, entries=True) == 1
            assert matching.late_expected_count(session, account_id=checking, entries=True) == 1
            assert matching.late_expected_count(session, account_id=savings, entries=True) == 0
            assert matching.late_expected_count(session) == 0

        # Its bank row comes, at another amount (the bill came in higher):
        # found and linked from the item's action.
        bank = _imported(
            c,
            migrated_engine,
            CHECKING,
            "-71.00",
            today() - timedelta(days=9),
            payee="EXAMPLE LANDSCAPING",
        )
        found = _ok(c.get(f"/expected/{entered}/candidates"))
        assert bank in [r["transaction_id"] for r in found["rows"]]
        _ok(c.post("/matching/match", json={"expected_id": entered, "posted_id": bank}))
        assert entered not in _unmatched(c)
        assert _counts(c)["unmatched_entries"] == 0

    def test_a_bank_row_the_matcher_settles_removes_it(
        self, seeded: TestClient, pinned_clock: PinnedClock, migrated_engine: Engine
    ) -> None:
        c = seeded
        entered = _entered(c, pinned_clock, days_ago=10)
        assert _counts(c)["unmatched_entries"] == 1
        _imported(
            c,
            migrated_engine,
            CHECKING,
            "-64.00",
            today() - timedelta(days=10),
            payee="EXAMPLE LANDSCAPING",
        )
        _ok(c.post("/matching/run"))
        assert _unmatched(c).get(entered, {}).get("attention") is None
        assert _counts(c)["unmatched_entries"] == 0

    def test_inside_the_window_it_is_listed_nowhere(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """Seven days by default (a 5-day entry match window plus 2): the
        bank row may still come."""
        c = seeded
        inside = _entered(c, pinned_clock, days_ago=7)
        assert _unmatched(c)[inside]["attention"] is None
        counts = _counts(c)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (0, 0)
        pinned_clock.advance(timedelta(days=1))
        assert _unmatched(c)[inside]["attention"] == "unmatched_entry"
        assert _counts(c)["unmatched_entries"] == 1

    def test_one_no_bank_feeds_is_never_listed(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """On an account no bank feeds, no bank row will come: the entered
        occurrence is simply recorded."""
        c = seeded
        cash = _entered(c, pinned_clock, days_ago=20, account=WALLET)
        assert _unmatched(c)[cash]["attention"] is None
        counts = _counts(c)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (0, 0)


# ---------------------------------------------------------------------------
# The detail read
# ---------------------------------------------------------------------------


class TestDescribe:
    def test_a_recurring_bill_names_its_next_date(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        detail = _ok(c.get(f"/expected/{schedule['late']}"))
        later = sorted(i["date"] for i in schedule["instances"] if i["date"] > str(schedule["due"]))
        assert detail["open"] is True
        assert detail["recurring"] is True and detail["one_time"] is False
        assert detail["next_date"] == later[0]
        assert detail["ledger_today"] == today().isoformat()
        assert detail["attention"] == "late_bill"
        assert detail["account_name"] == "Everyday"
        assert Decimal(detail["amount"]) == Decimal("-80.00")
        assert detail["resolution"] is None

    def test_next_date_reads_past_a_skipped_occurrence(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        from purser.core import forecasting

        (following,) = [i for i in schedule["instances"] if i["date"] > str(schedule["due"])]
        _ok(c.post(f"/expected/{following['transaction_id']}/skip"))
        slots = forecasting.occurrences_after(
            "FREQ=MONTHLY", dtstart=schedule["due"], day=date.fromisoformat(following["date"])
        )
        detail = _ok(c.get(f"/expected/{schedule['late']}"))
        # The slot after the skipped one: no instance exists for it yet.
        assert detail["next_date"] == next(slots).isoformat()

    def test_a_one_time_payment_has_no_next_date(self, seeded: TestClient) -> None:
        detail = _ok(seeded.get(f"/expected/{_once(seeded)}"))
        assert (detail["one_time"], detail["recurring"], detail["next_date"]) == (True, False, None)

    def test_a_transfer_names_its_other_account(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        late = _monthly(seeded, pinned_clock, amount="-300.00", counterparty=SAVINGS)["late"]
        detail = _ok(seeded.get(f"/expected/{late}"))
        assert (detail["flow"], detail["account_name"], detail["counterparty_name"]) == (
            "transfer",
            "Everyday",
            "Reserve",
        )

    def test_an_uncleared_imported_row_marked_paid_still_says_what_settled_it(
        self, seeded: TestClient, migrated_engine: Engine
    ) -> None:
        """A file import's uncleared row keeps origin ``import`` when it is
        marked paid: the read after it, and a retry, still answer."""
        c = seeded
        check = _imported(
            c,
            migrated_engine,
            WALLET,
            "-120.00",
            today() - timedelta(days=2),
            payee="CHECK 1042",
            status="expected",
        )
        row = _unmatched(c)[check]
        assert (row["attention"], row["connected"]) == ("late_bill", False)
        _ok(c.post(f"/expected/{check}/settle", json={"amount": "-120.00"}))
        detail = _ok(c.get(f"/expected/{check}"))
        assert detail["open"] is False
        found = detail["resolution"]
        assert (found["kind"], found["status"], Decimal(found["amount"])) == (
            "posted",
            "posted",
            Decimal("-120.00"),
        )
        again = c.post(f"/expected/{check}/settle", json={"amount": "-120.00"})
        assert again.status_code == 409
        assert again.json()["detail"]["resolution"]["kind"] == "posted"

    def test_an_uncleared_import_remains_readable_after_mark_paid(
        self, seeded: TestClient, migrated_engine: Engine
    ) -> None:
        bill = _imported(seeded, migrated_engine, WALLET, "-8.00", today(), status="expected")
        _ok(seeded.post(f"/expected/{bill}/settle"))
        resolved = _ok(seeded.get(f"/expected/{bill}"))
        assert resolved["resolution"]["kind"] == "posted"
        assert resolved["open"] is False

    def test_an_unknown_row_is_404(self, seeded: TestClient) -> None:
        assert seeded.get(f"/expected/{uuid.uuid4()}").status_code == 404
        assert seeded.post(f"/expected/{uuid.uuid4()}/remind").status_code == 404


# ---------------------------------------------------------------------------
# Find payment
# ---------------------------------------------------------------------------


class TestFindPayment:
    def test_first_search_widens_once_and_ranks_by_text_and_amount(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=40, payee="Violet Kiln", amount="-70.00")
        due = schedule["due"]
        url = f"/expected/{schedule['late']}/candidates"

        def bank(amount: str, days: int, payee: str) -> str:
            return _imported(
                c, migrated_engine, CHECKING, amount, due - timedelta(days=days), payee
            )

        similar = bank("-38.25", 0, "Violets Kilns")
        closer = bank("-66.00", 2, "Maple Cart")
        closest_date = bank("-74.00", 1, "Cedar Cart")
        too_far = bank("-70.00", 31, "Violet Kiln")

        weak = _ok(c.get(url))
        assert (weak["days"], weak["automatic_days"], weak["wider_days"]) == (30, 3, 90)
        assert [r["transaction_id"] for r in weak["rows"]] == [closest_date, closer, similar]

        exact = bank("-70.00", 4, "Market Stall")
        both = bank("-70.00", 7, "POS VIOLET KILN SAMPLE TOWN")
        text_only = bank("-71.00", 15, "VIOLET POS")
        full_name = bank("-75.00", 8, "POS VIOLET KILN")
        first = _ok(c.get(url))
        assert (first["days"], first["automatic_days"], first["wider_days"]) == (30, 3, 90)
        assert first == _ok(c.get(url, params={"days": 30}))
        assert [r["transaction_id"] for r in first["rows"]] == [
            both,
            exact,
            text_only,
            full_name,
            closest_date,
            closer,
            similar,
        ]
        assert first["rows"][0]["in_automatic_window"] is False
        assert first["rows"][-1]["in_automatic_window"] is True

        narrow = _ok(c.get(url, params={"days": 0}))
        assert (narrow["days"], narrow["automatic_days"], narrow["wider_days"]) == (0, 3, 30)
        assert [r["transaction_id"] for r in narrow["rows"]] == [similar]
        wider = _ok(c.get(url, params={"days": first["wider_days"]}))
        assert (wider["days"], wider["wider_days"]) == (90, 365)
        assert too_far in [r["transaction_id"] for r in wider["rows"]]
        stats = _ok(c.post("/matching/run"))
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)

    @pytest.mark.parametrize(
        ("bank_payee", "ranks_as_payee"),
        [("SHOE OUTLET #1102 BRAMBLEMERE", False), ("BRAMBLEMERE BILL PAY", True)],
        ids=["town-at-end", "first-word"],
    )
    def test_only_a_full_payee_match_can_keep_the_automatic_window(
        self,
        seeded: TestClient,
        migrated_engine: Engine,
        pinned_clock: PinnedClock,
        bank_payee: str,
        ranks_as_payee: bool,
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=10, payee="Bramblemere Water")
        due = schedule["due"]
        named = _imported(c, migrated_engine, CHECKING, "-38.25", due, bank_payee)
        closer = _imported(c, migrated_engine, CHECKING, "-76.00", due, "Maple Cart")
        expected_order = [named, closer] if ranks_as_payee else [closer, named]
        url = f"/expected/{schedule['late']}/candidates"

        narrow = _ok(c.get(url, params={"days": 3}))
        assert [r["transaction_id"] for r in narrow["rows"]] == expected_order

        exact = _imported(
            c, migrated_engine, CHECKING, "-80.00", due - timedelta(days=7), "Bramblemere Water"
        )
        first = _ok(c.get(url))
        assert (first["days"], first["automatic_days"], first["wider_days"]) == (30, 3, 90)
        assert [r["transaction_id"] for r in first["rows"]] == [exact, *expected_order]

    @pytest.mark.parametrize(
        ("amount", "text", "criteria"),
        [
            ("-80.00", "Maple Cart", {}),
            ("-71.00", "TILL VIOLET KILN POS", {}),
            (
                "-71.00",
                "PAY LR PRT 84",
                {"payee_match": "contains", "payee_match_texts": [{"text": "LR PRT"}]},
            ),
        ],
        ids=["exact-amount", "whole-payee", "schedule-text"],
    )
    def test_a_hit_keeps_the_first_search_in_the_automatic_window(
        self,
        seeded: TestClient,
        migrated_engine: Engine,
        pinned_clock: PinnedClock,
        amount: str,
        text: str,
        criteria: dict[str, Any],
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=10, payee="Violet Kiln", **criteria)
        on = schedule["due"]
        near = _imported(c, migrated_engine, CHECKING, amount, on, text)
        _imported(c, migrated_engine, CHECKING, "-80.00", on - timedelta(days=7), "Violet Kiln")
        first = _ok(c.get(f"/expected/{schedule['late']}/candidates"))
        assert (first["days"], first["automatic_days"], first["wider_days"]) == (3, 3, 30)
        assert [r["transaction_id"] for r in first["rows"]] == [near]

    def test_a_pending_authorization_is_not_a_posted_payment(
        self, seeded: TestClient, migrated_engine: Engine
    ) -> None:
        bill = _once(seeded)
        pending = _imported(seeded, migrated_engine, CHECKING, "-55.00", today(), status="pending")
        result = _ok(seeded.get(f"/expected/{bill}/candidates"))
        assert pending not in [row["transaction_id"] for row in result["rows"]]
        assert seeded.post(f"/expected/{bill}/link", json={"posted_id": pending}).status_code == 422
        assert _row(bill).status == "expected"

    def test_candidates_are_ranked_and_search_more_dates_widens(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=40)
        due: date = schedule["due"]
        near_other = _imported(
            c, migrated_engine, CHECKING, "-12.00", due + timedelta(days=1), payee="Coffee Cart"
        )
        near_payee = _imported(
            c, migrated_engine, CHECKING, "-91.50", due + timedelta(days=2), payee="City Power"
        )
        far_exact = _imported(
            c, migrated_engine, CHECKING, "-80.00", due + timedelta(days=20), payee="CTY PWR 0042"
        )
        # Never a candidate: money in, another account, a row a match holds.
        _imported(c, migrated_engine, CHECKING, "80.00", due, payee="City Power refund")
        _imported(c, migrated_engine, SAVINGS, "-80.00", due, payee="City Power")
        held = _imported(c, migrated_engine, CHECKING, "-55.00", due, payee="Chimney Sweep")
        other_bill = _once(c, late_days=40)
        _ok(c.post("/matching/match", json={"expected_id": other_bill, "posted_id": held}))

        first = _ok(c.get(f"/expected/{schedule['late']}/candidates"))
        assert (first["days"], first["automatic_days"], first["wider_days"]) == (3, 3, 30)
        assert [r["transaction_id"] for r in first["rows"]] == [near_payee, near_other]
        top = first["rows"][0]
        assert (top["days_apart"], Decimal(top["amount_difference"])) == (2, Decimal("-11.50"))
        assert top["in_automatic_window"] is True
        assert first["truncated"] is False

        wider = _ok(c.get(f"/expected/{schedule['late']}/candidates", params={"days": 30}))
        assert (wider["days"], wider["wider_days"]) == (30, 90)
        # The row of exactly the amount comes first, however far its date.
        assert [r["transaction_id"] for r in wider["rows"]] == [far_exact, near_payee, near_other]
        assert wider["rows"][0]["in_automatic_window"] is False
        assert wider["rows"][0]["days_apart"] == 20

        widest = _ok(c.get(f"/expected/{schedule['late']}/candidates", params={"days": 365}))
        assert widest["wider_days"] is None
        assert (
            c.get(f"/expected/{schedule['late']}/candidates", params={"days": 366}).status_code
            == 422
        )

    def test_linking_a_late_row_of_another_amount_settles_the_bill(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=40)
        bank = _imported(
            c,
            migrated_engine,
            CHECKING,
            "-91.50",
            schedule["due"] + timedelta(days=25),
            payee="CTY PWR 0042",
        )
        # The automatic criteria are untouched: on its own the matcher
        # neither settles nor proposes a row this far off.
        stats = _ok(c.post("/matching/run"))
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
        assert _unmatched(c)[schedule["late"]]["attention"] == "late_bill"

        out = _ok(c.post(f"/expected/{schedule['late']}/link", json={"posted_id": bank}))
        assert (out["status"], out["posted_id"]) == ("void", bank)
        with purser.db.get_sessionmaker()() as session:
            match = session.get(Match, uuid.UUID(out["match_id"]))
            assert match is not None
            assert (match.state, Decimal(match.variance)) == ("confirmed", Decimal("-11.50"))
            assert match.decided_by is not None
        assert schedule["late"] not in _unmatched(c)
        # (Made forty days ago, the series has a second late occurrence.)
        assert _counts(c)["late_bills"] == 1

        detail = _ok(c.get(f"/expected/{schedule['late']}"))
        assert detail["open"] is False
        found = detail["resolution"]
        assert (found["kind"], found["auto"], found["transaction_id"]) == (
            "matched",
            False,
            bank,
        )
        assert (Decimal(found["amount"]), found["payee"]) == (Decimal("-91.50"), "City Power")

    def test_a_retried_link_changes_nothing_and_says_what_settled_it(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        bank = _imported(c, migrated_engine, CHECKING, "-80.00", today(), payee="City Power")
        other = _imported(c, migrated_engine, CHECKING, "-80.00", today(), payee="City Power")
        _ok(c.post(f"/expected/{schedule['late']}/link", json={"posted_id": bank}))

        for posted in (bank, other):
            again = c.post(f"/expected/{schedule['late']}/link", json={"posted_id": posted})
            assert again.status_code == 409, again.text
            detail = again.json()["detail"]
            assert detail["code"] == "expected_settled"
            assert detail["resolution"] == {
                "kind": "matched",
                "auto": False,
                "status": None,
                "transaction_id": bank,
                "date": today().isoformat(),
                "amount": None,
                "payee": None,
                "description": None,
            }
            assert "no longer open" in detail["message"]
        with purser.db.get_sessionmaker()() as session:
            confirmed = (
                session.execute(select(Match).where(Match.state == "confirmed")).scalars().all()
            )
        assert [str(m.posted_id) for m in confirmed] == [bank]
        # The other row was not taken: it is still a candidate for another bill.
        assert _current(other) == other

    def test_a_bank_row_taken_meanwhile_is_refused_and_the_bill_stays_open(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        bank = _imported(c, migrated_engine, CHECKING, "-80.00", today(), payee="City Power")
        other_bill = _once(c, amount="-80.00")
        _ok(c.post(f"/expected/{other_bill}/link", json={"posted_id": bank}))

        refused = c.post(f"/expected/{schedule['late']}/link", json={"posted_id": bank})
        assert refused.status_code == 422, refused.text
        assert "matched to expected" in refused.json()["detail"]
        assert _ok(c.get(f"/expected/{schedule['late']}"))["open"] is True
        # ...and the list it is picked from no longer offers the row.
        rows = _ok(c.get(f"/expected/{schedule['late']}/candidates", params={"days": 30}))["rows"]
        assert bank not in [r["transaction_id"] for r in rows]

    def test_an_unmatched_entry_finds_its_transaction_at_another_amount(
        self, seeded: TestClient, migrated_engine: Engine
    ) -> None:
        c = seeded
        entry = _entry(c, days_ago=9, amount="-23.40")
        # The bank posted it with a tip: no automatic fit (decision 222).
        bank = _imported(
            c,
            migrated_engine,
            CHECKING,
            "-26.40",
            today() - timedelta(days=8),
            payee="CORNER HDWE",
        )
        stats = _ok(c.post("/matching/run"))
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
        found = _ok(c.get(f"/expected/{entry}/candidates"))
        assert found["automatic_days"] == 5
        assert [r["transaction_id"] for r in found["rows"]] == [bank]
        _ok(c.post(f"/expected/{entry}/link", json={"posted_id": bank}))
        assert _counts(c)["unmatched_entries"] == 0

    def test_the_card_and_action_show_the_same_receiving_account_amount(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        bill = _monthly(seeded, pinned_clock, amount="125.00", counterparty=SAVINGS)["late"]
        card = _unmatched(seeded)[bill]
        detail = _ok(seeded.get(f"/expected/{bill}"))
        assert card["account_id"] == detail["account_id"]
        assert Decimal(card["amount"]) == Decimal(detail["amount"]) == Decimal("125.00")

    def test_only_a_posted_bank_row_is_offered_and_linked(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        """A pending bank row can still change or vanish: it is not listed,
        and linking it is refused until the bank posts it."""
        c = seeded
        late = _monthly(c, pinned_clock)["late"]
        due = today() - timedelta(days=4)
        pending = _imported(
            c, migrated_engine, CHECKING, "-80.00", due, payee="City Power", status="pending"
        )
        posted = _imported(c, migrated_engine, CHECKING, "-81.00", due, payee="City Power")
        rows = _ok(c.get(f"/expected/{late}/candidates"))["rows"]
        assert [r["transaction_id"] for r in rows] == [posted]
        refused = c.post(f"/expected/{late}/link", json={"posted_id": pending})
        assert refused.status_code == 422, refused.text
        assert "must be posted" in refused.json()["detail"]
        assert _ok(c.get(f"/expected/{late}"))["open"] is True

    @pytest.mark.parametrize(("days_apart", "searched"), [(0, 3), (7, 30)])
    def test_a_transfer_is_found_on_either_account(
        self,
        seeded: TestClient,
        migrated_engine: Engine,
        pinned_clock: PinnedClock,
        days_apart: int,
        searched: int,
    ) -> None:
        c = seeded
        late = _monthly(c, pinned_clock, amount="-300.00", counterparty=SAVINGS)["late"]
        posted_on = today() - timedelta(days=4 + days_apart)
        out_row = _imported(
            c, migrated_engine, CHECKING, "-300.00", posted_on, payee="TRANSFER OUT"
        )
        in_row = _imported(c, migrated_engine, SAVINGS, "300.00", posted_on, payee="TRANSFER IN")
        found = _ok(c.get(f"/expected/{late}/candidates"))
        assert found["days"] == searched
        assert {(r["transaction_id"], r["account_name"]) for r in found["rows"]} == {
            (out_row, "Everyday"),
            (in_row, "Reserve"),
        }


# ---------------------------------------------------------------------------
# Mark paid / Mark received / Record transfer
# ---------------------------------------------------------------------------


class TestSettle:
    def test_a_connected_account_cannot_post_a_second_copy(self, seeded: TestClient) -> None:
        bill = _once(seeded, account=CHECKING)
        assert seeded.post(f"/expected/{bill}/settle").status_code == 422
        assert _row(bill).status == "expected"

    def test_payment_preserves_direction_and_records_an_actual_date(
        self, seeded: TestClient
    ) -> None:
        bill = _once(seeded, account=WALLET)
        tomorrow = (today() + timedelta(days=1)).isoformat()
        for invalid in ({"amount": "25.00"}, {"date": tomorrow}):
            assert seeded.post(f"/expected/{bill}/settle", json=invalid).status_code == 422
        assert _row(bill).status == "expected"

    def test_mark_paid_records_the_actual_amount_and_date_once(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, account=WALLET, amount="-80.00")
        paid_on = today() - timedelta(days=1)
        before = _balance(c, WALLET)

        out = _ok(
            c.post(
                f"/expected/{schedule['late']}/settle",
                json={"amount": "-84.25", "date": paid_on.isoformat()},
            )
        )
        assert (out["status"], out["date"]) == ("posted", paid_on.isoformat())
        row = _row(schedule["late"])
        assert row.status == "posted" and row.date == paid_on
        # The slot is the one the rule made: the series did not move.
        assert row.occurrence_date == schedule["due"]
        assert sorted(Decimal(p.amount) for p in row.postings) == [
            Decimal("-84.25"),
            Decimal("84.25"),
        ]
        assert _balance(c, WALLET) == before + Decimal("-84.25")
        assert _counts(c)["late_bills"] == 0

        # A retry (a second click, a repeated request) settles nothing more.
        again = c.post(
            f"/expected/{schedule['late']}/settle",
            json={"amount": "-84.25", "date": paid_on.isoformat()},
        )
        assert again.status_code == 409, again.text
        found = again.json()["detail"]["resolution"]
        assert (found["kind"], found["status"], found["date"]) == (
            "posted",
            "posted",
            paid_on.isoformat(),
        )
        assert _balance(c, WALLET) == before + Decimal("-84.25")
        detail = _ok(c.get(f"/expected/{schedule['late']}"))
        assert Decimal(detail["resolution"]["amount"]) == Decimal("-84.25")
        # The rest of the series is still planned, each occurrence once.
        instances = _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
        assert [i["transaction_id"] for i in instances] == [
            i["transaction_id"]
            for i in schedule["instances"]
            if i["transaction_id"] != schedule["late"]
        ]

    def test_mark_paid_is_refused_where_a_bank_feeds_the_account(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """The bank's own row for the payment will arrive: recording it by
        hand as well would count it twice, so it is found and linked."""
        c = seeded
        late = _monthly(c, pinned_clock)["late"]
        refused = c.post(f"/expected/{late}/settle", json={"amount": "-80.00"})
        assert refused.status_code == 422, refused.text
        assert "has a bank feed" in refused.json()["detail"]
        assert _row(late).status == "expected"
        # A transfer with a feed on either side is the same.
        transfer = _monthly(c, pinned_clock, account=WALLET, amount="-20.00", counterparty=SAVINGS)
        assert c.post(f"/expected/{transfer['late']}/settle").status_code == 422

    def test_post_is_refused_where_mark_paid_is(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """Post on an entry still expected would count the money twice for
        the same reason Mark paid does (#1609): the same refusal, whatever
        made the entry."""
        c = seeded
        planned = _planned(c, pinned_clock)
        late = _monthly(c, pinned_clock)["late"]
        transfer = _monthly(c, pinned_clock, account=WALLET, amount="-20.00", counterparty=SAVINGS)
        for row in (planned, late, transfer["late"]):
            paid = c.post(f"/expected/{row}/settle")
            posted = c.post(f"/transactions/{row}/post")
            assert posted.status_code == paid.status_code == 422, posted.text
            assert posted.json() == paid.json()
            assert _row(row).status == "expected"
        # With no feed on any of its accounts it posts as it stands.
        cash = _once(c, account=WALLET)
        assert _ok(c.post(f"/transactions/{cash}/post"))["status"] == "posted"

    def test_mark_paid_takes_no_future_date_and_no_change_of_direction(
        self, seeded: TestClient
    ) -> None:
        c = seeded
        late = _once(c, account=WALLET, amount="-55.00")
        tomorrow = (today() + timedelta(days=1)).isoformat()
        future = c.post(f"/expected/{late}/settle", json={"date": tomorrow})
        assert future.status_code == 422 and "today or earlier" in future.json()["detail"]
        flipped = c.post(f"/expected/{late}/settle", json={"amount": "55.00"})
        assert flipped.status_code == 422 and "direction" in flipped.json()["detail"]
        assert _row(late).status == "expected"
        _ok(c.post(f"/expected/{late}/settle", json={"date": today().isoformat()}))

    def test_mark_paid_as_planned_needs_no_values(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        late = _once(c, account=WALLET, amount="-55.00")
        out = _ok(c.post(f"/expected/{late}/settle"))
        row = _row(late)
        assert out["status"] == "posted"
        assert row.date == today() - timedelta(days=3)
        # Posted as planned: no edit, so no pin and no override recorded.
        assert row.schedule_pinned_at is None

    def test_mark_received_keeps_the_money_coming_in(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        late = _monthly(
            c, pinned_clock, account=WALLET, amount="40.00", payee="Yard Sale", category=SALARY
        )["late"]
        _ok(c.post(f"/expected/{late}/settle", json={"amount": "52.00"}))
        assert _balance(c, WALLET) == Decimal("52.00")

    def test_record_transfer_posts_both_legs_together(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        late = _monthly(c, pinned_clock, account=WALLET, amount="-20.00", counterparty=ENVELOPE)[
            "late"
        ]
        _ok(c.post(f"/expected/{late}/settle", json={"amount": "-25.00"}))
        row = _row(late)
        assert row.status == "posted"
        assert {p.account.path: Decimal(p.amount) for p in row.postings} == {
            WALLET: Decimal("-25.00"),
            ENVELOPE: Decimal("25.00"),
        }
        assert _balance(c, WALLET) == Decimal("-25.00")
        assert _balance(c, ENVELOPE) == Decimal("25.00")
        assert c.post(f"/expected/{late}/settle", json={"amount": "-25.00"}).status_code == 409
        assert _balance(c, ENVELOPE) == Decimal("25.00")


# ---------------------------------------------------------------------------
# Change expected date
# ---------------------------------------------------------------------------


class TestReschedule:
    def test_only_this_payment_moves_and_the_series_keeps_its_slots(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        others = {
            i["transaction_id"]: i["date"]
            for i in schedule["instances"]
            if i["transaction_id"] != schedule["late"]
        }
        new_date = today() + timedelta(days=7)

        out = _ok(
            c.post(f"/expected/{schedule['late']}/reschedule", json={"date": new_date.isoformat()})
        )
        assert (out["status"], out["date"]) == ("expected", new_date.isoformat())
        row = _row(schedule["late"])
        assert (row.date, row.occurrence_date) == (new_date, schedule["due"])
        assert row.schedule_pinned_at is not None

        # Materializing again neither moves it back nor fills the slot twice,
        # and no other occurrence moved.
        _ok(c.post("/schedules/materialize"))
        after = _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
        dates = {i["transaction_id"]: i["date"] for i in after}
        assert dates[schedule["late"]] == new_date.isoformat()
        assert {k: dates[k] for k in others} == others
        slots = [i["occurrence_date"] for i in after]
        assert len(slots) == len(set(slots))
        assert slots.count(str(schedule["due"])) == 1
        # No longer late, so no longer listed; and it counts in the forecast
        # on its new day, not today.
        assert schedule["late"] not in {
            k for k, r in _unmatched(c).items() if r["attention"] is not None
        }
        days = _ok(c.get("/forecast", params={"account": CHECKING, "days": 14}))["days"]
        when = {
            e["transaction_id"]: d["date"]
            for d in days
            for e in d["events"]
            if e["transaction_id"] == schedule["late"]
        }
        assert when == {schedule["late"]: new_date.isoformat()}

    def test_the_match_window_follows_the_new_date(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=20)
        bank = _imported(
            c, migrated_engine, CHECKING, "-80.00", today() - timedelta(days=1), payee="City Power"
        )
        # Twenty days from the planned date: outside what the matcher checks.
        stats = _ok(c.post("/matching/run"))
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)

        _ok(c.post(f"/expected/{schedule['late']}/reschedule", json={"date": today().isoformat()}))
        # ...and now it is one day away: every criterion agrees, so it matches.
        stats = _ok(c.post("/matching/run"))
        assert (stats["auto_matched"], stats["rule_confirmed"], stats["proposed"]) == (1, 0, 0)
        with purser.db.get_sessionmaker()() as session:
            (match,) = session.execute(select(Match)).scalars().all()
            assert (str(match.expected_id), str(match.posted_id), match.state) == (
                schedule["late"],
                bank,
                "confirmed",
            )

    def test_a_planned_one_off_moves_too(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        planned = _planned(c, pinned_clock)
        tomorrow = today() + timedelta(days=1)
        _ok(c.post(f"/expected/{planned}/reschedule", json={"date": tomorrow.isoformat()}))
        assert _row(planned).date == tomorrow
        assert _counts(c)["late_bills"] == 0
        # ...and it is a bill again the day after its new date.
        pinned_clock.advance(timedelta(days=2))
        assert _unmatched(c)[planned]["attention"] == "late_bill"


# ---------------------------------------------------------------------------
# Skip this payment / Cancel planned payment
# ---------------------------------------------------------------------------


class TestSkip:
    def test_skipping_one_payment_leaves_the_series(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        next_date = _ok(c.get(f"/expected/{schedule['late']}"))["next_date"]
        out = _ok(c.post(f"/expected/{schedule['late']}/skip"))
        assert out["status"] == "void"
        after = _ok(c.get(f"/schedules/{schedule['id']}"))
        assert after["status"] == "active"
        assert after["next_due"] == next_date
        # The slot stays filled: it does not come back.
        _ok(c.post("/schedules/materialize"))
        live = _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
        assert str(schedule["due"]) not in {i["occurrence_date"] for i in live}

        again = c.post(f"/expected/{schedule['late']}/skip")
        assert again.status_code == 409
        assert again.json()["detail"]["resolution"]["kind"] == "skipped"

    def test_cancelling_a_one_time_payment_finishes_its_schedule(self, seeded: TestClient) -> None:
        c = seeded
        late = _once(c)
        schedule_id = _ok(c.get(f"/expected/{late}"))["schedule_id"]
        _ok(c.post(f"/expected/{late}/skip"))
        assert _ok(c.get(f"/schedules/{schedule_id}"))["status"] == "ended"
        assert _ok(c.get(f"/expected/{late}"))["resolution"]["kind"] == "cancelled"

    def test_cancelling_a_planned_one_off_by_hand(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        planned = _planned(c, pinned_clock)
        _ok(c.post(f"/expected/{planned}/skip"))
        assert _row(planned).status == "void"
        assert _ok(c.get(f"/expected/{planned}"))["resolution"]["kind"] == "cancelled"
        assert _counts(c)["late_bills"] == 0


# ---------------------------------------------------------------------------
# Remind me tomorrow
# ---------------------------------------------------------------------------


class TestRemind:
    def test_it_hides_the_alert_for_the_rest_of_the_ledger_day(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        # Half a minute before midnight (the suite's ledger zone is UTC).
        day = today()
        pinned_clock.set(datetime(day.year, day.month, day.day, 23, 59, 30, tzinfo=UTC))
        schedule = _monthly(c, pinned_clock)
        entry = _entry(c, days_ago=9)
        before = _row(schedule["late"])
        forecast_before = _ok(c.get("/forecast", params={"account": CHECKING, "days": 7}))

        out = _ok(c.post(f"/expected/{schedule['late']}/remind"))
        tomorrow = (day + timedelta(days=1)).isoformat()
        assert out["remind_on"] == tomorrow
        _ok(c.post(f"/expected/{entry}/remind"))

        rows = _unmatched(c)
        assert rows[schedule["late"]]["attention"] is None
        assert rows[schedule["late"]]["remind_on"] == tomorrow
        # Still late, still listed by the report: only the alert is quiet.
        assert rows[schedule["late"]]["late"] is True
        counts = _counts(c)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (0, 0)
        with purser.db.get_sessionmaker()() as session:
            assert attention.picture(session)["groups"] == []
            assert matching.late_expected_count(session) == 0

        # Nothing else moved: date, slot, pin, amount and the forecast.
        after = _row(schedule["late"])
        assert (after.date, after.occurrence_date, after.schedule_pinned_at, after.status) == (
            before.date,
            before.occurrence_date,
            None,
            "expected",
        )
        assert _ok(c.get("/forecast", params={"account": CHECKING, "days": 7})) == forecast_before

        # A minute later it is the next ledger day: both are listed again.
        pinned_clock.advance(timedelta(minutes=1))
        assert today() == day + timedelta(days=1)
        rows = _unmatched(c)
        assert rows[schedule["late"]]["attention"] == "late_bill"
        assert rows[schedule["late"]]["remind_on"] is None
        assert rows[entry]["attention"] == "unmatched_entry"
        counts = _counts(c)
        assert (counts["late_bills"], counts["unmatched_entries"]) == (1, 1)

    def test_the_day_is_the_household_ledger_day(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        _ok(c.put("/config", json={"timezone": "America/Chicago"}))
        # 05:30 UTC in winter is 23:30 the evening before in Chicago.
        utc_day = today()
        pinned_clock.set(datetime(utc_day.year, 1, 15, 5, 30, tzinfo=UTC))
        ledger_day = date(utc_day.year, 1, 14)
        late = _once(c)
        out = _ok(c.post(f"/expected/{late}/remind"))
        assert out["remind_on"] == (ledger_day + timedelta(days=1)).isoformat()
        assert _counts(c)["late_bills"] == 0
        # 06:00 UTC is local midnight: the next ledger day has begun.
        pinned_clock.advance(timedelta(minutes=30))
        assert _counts(c)["late_bills"] == 1

    def test_a_reminded_bill_still_matches(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=2)
        _ok(c.post(f"/expected/{schedule['late']}/remind"))
        _imported(
            c,
            migrated_engine,
            CHECKING,
            "-80.00",
            today() - timedelta(days=2),
            payee="City Power",
        )
        stats = _ok(c.post("/matching/run"))
        assert stats["auto_matched"] == 1
        assert _row(schedule["late"]).status == "void"

    def test_only_the_reminder_is_written_and_it_is_audited(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        late = _monthly(c, pinned_clock)["late"]
        _ok(c.post(f"/expected/{late}/remind"))
        _ok(c.post(f"/expected/{late}/remind"))  # the same day again: nothing to write
        with purser.db.get_sessionmaker()() as session:
            actions = [
                (a.action, (a.before_after or {}).get("after"))
                for a in session.execute(
                    select(AuditLog)
                    .where(AuditLog.entity_id == uuid.UUID(late))
                    .order_by(AuditLog.seq)
                ).scalars()
                if a.action.startswith("transaction.")
            ]
        tomorrow = (today() + timedelta(days=1)).isoformat()
        # The row's creation, then the reminder: no edit, no pin, no status.
        assert [a for a, _ in actions] == ["transaction.create", "transaction.remind"]
        assert actions[1][1] == {"remind_on": tomorrow}


# ---------------------------------------------------------------------------
# Stale requests and races
# ---------------------------------------------------------------------------


def _session() -> Any:
    return purser.db.get_sessionmaker()()


def _writer(session: Any) -> ApiToken:
    token = session.execute(
        select(ApiToken).where(ApiToken.scopes.any("write")).limit(1)
    ).scalar_one()
    assert isinstance(token, ApiToken)
    return token


def _in_thread(work: Callable[[], None]) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def _blocked(engine: Engine, thread: threading.Thread) -> bool:
    """True once a backend waits on a lock, False when the thread finished
    first (it never waited)."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not thread.is_alive():
            return False
        with engine.connect() as conn:
            waiting = conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                )
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    raise AssertionError("the second request neither waited nor finished")


class TestStaleAndRaces:
    def test_every_action_on_a_bill_the_matcher_settled_says_so(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=2)
        bank = _imported(
            c,
            migrated_engine,
            CHECKING,
            "-80.00",
            today() - timedelta(days=1),
            payee="City Power",
        )
        # The page was loaded, then a sync's matching pass settled the bill.
        assert _ok(c.post("/matching/run"))["auto_matched"] == 1
        late = schedule["late"]
        calls: list[tuple[str, dict[str, Any] | None]] = [
            (f"/expected/{late}/link", {"posted_id": bank}),
            (f"/expected/{late}/settle", {"amount": "-80.00"}),
            (f"/expected/{late}/reschedule", {"date": today().isoformat()}),
            (f"/expected/{late}/skip", None),
            (f"/expected/{late}/remind", None),
        ]
        before = _row(late)
        for path, body in calls:
            resp = c.post(path, json=body) if body is not None else c.post(path)
            assert resp.status_code == 409, (path, resp.text)
            found = resp.json()["detail"]["resolution"]
            assert (found["kind"], found["auto"], found["transaction_id"]) == (
                "matched",
                True,
                bank,
            )
        assert c.get(f"/expected/{late}/candidates").status_code == 409
        after = _row(late)
        assert (after.status, after.date, after.remind_on, after.superseded_by) == (
            before.status,
            before.date,
            None,
            before.superseded_by,
        )
        # The refresh shows what settled it, with its amount and payee.
        found = _ok(c.get(f"/expected/{late}"))["resolution"]
        assert (found["payee"], Decimal(found["amount"])) == ("City Power", Decimal("-80.00"))

    def test_two_clicks_on_mark_paid_settle_once(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        late = uuid.UUID(_once(c, account=WALLET, amount="-55.00"))
        first = _session()
        try:
            expected.settle(first, tx_id=late, token=_writer(first), amount=Decimal("-60.00"))
            first.flush()

            def second() -> None:
                with _session() as session:
                    expected.settle(
                        session, tx_id=late, token=_writer(session), amount=Decimal("-61.00")
                    )
                    session.commit()

            thread, errors = _in_thread(second)
            # The second click waits for the first one's row lock...
            assert _blocked(migrated_engine, thread) is True
            first.commit()
            thread.join(timeout=10)
        finally:
            first.close()
        # ...and then sees the row settled: it changes nothing.
        (error,) = errors
        assert isinstance(error, expected.AlreadySettled)
        assert error.resolution["kind"] == "posted"
        assert _balance(c, WALLET) == Decimal("-60.00")

    def test_the_matching_pass_skips_a_bill_an_action_holds(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        """A person moves the bill's date while a sync's matching pass runs:
        the pass never waits for the held row; it skips it this time."""
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=2)
        late = uuid.UUID(schedule["late"])
        _imported(
            c,
            migrated_engine,
            CHECKING,
            "-80.00",
            today() - timedelta(days=1),
            payee="City Power",
        )
        moved = today() + timedelta(days=30)
        first = _session()
        try:
            expected.reschedule(first, tx_id=late, date=moved, token=_writer(first))
            first.flush()
            stats: dict[str, int] = {}

            def matcher() -> None:
                with _session() as session:
                    stats.update(matching.run_matching(session))
                    session.commit()

            thread, errors = _in_thread(matcher)
            thread.join(timeout=20)
            assert not thread.is_alive(), "the matching pass waited for the held row"
            assert errors == []
            first.commit()
        finally:
            first.close()
        assert stats["auto_matched"] == 0
        row = _row(str(late))
        assert (row.status, row.date) == ("expected", moved)
        with _session() as session:
            assert (
                session.execute(select(Match).where(Match.state == "confirmed")).scalars().all()
                == []
            )

    def test_an_action_waits_for_the_matcher_and_then_sees_its_match(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock, late_days=2)
        late = uuid.UUID(schedule["late"])
        bank = _imported(
            c,
            migrated_engine,
            CHECKING,
            "-80.00",
            today() - timedelta(days=1),
            payee="City Power",
        )
        first = _session()
        try:
            assert matching.run_matching(first)["auto_matched"] == 1
            first.flush()

            def second() -> None:
                with _session() as session:
                    expected.skip(session, tx_id=late, token=_writer(session))
                    session.commit()

            thread, errors = _in_thread(second)
            assert _blocked(migrated_engine, thread) is True
            first.commit()
            thread.join(timeout=10)
        finally:
            first.close()
        (error,) = errors
        assert isinstance(error, expected.AlreadySettled)
        assert (error.resolution["kind"], str(error.resolution["transaction_id"])) == (
            "matched",
            live_revision_id(bank),
        )
        # The match stands; the skip did not overwrite the settlement.
        row = _row(str(late))
        assert (row.status, str(row.superseded_by)) == ("void", bank)

    def test_a_link_and_a_skip_of_one_bill_do_one_thing(
        self, seeded: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        schedule = _monthly(c, pinned_clock)
        late = uuid.UUID(schedule["late"])
        bank = uuid.UUID(
            _imported(c, migrated_engine, CHECKING, "-80.00", today(), payee="City Power")
        )
        first = _session()
        try:
            expected.skip(first, tx_id=late, token=_writer(first))
            first.flush()

            def second() -> None:
                with _session() as session:
                    expected.link(session, tx_id=late, posted_id=bank, token=_writer(session))
                    session.commit()

            thread, errors = _in_thread(second)
            assert _blocked(migrated_engine, thread) is True
            first.commit()
            thread.join(timeout=10)
        finally:
            first.close()
        (error,) = errors
        assert isinstance(error, expected.AlreadySettled)
        assert error.resolution["kind"] == "skipped"
        with _session() as session:
            assert session.execute(select(Match)).scalars().all() == []

    def test_a_read_only_token_cannot_act(
        self, seeded: TestClient, pinned_clock: PinnedClock
    ) -> None:
        c = seeded
        late = _monthly(c, pinned_clock)["late"]
        token = _ok(c.post("/tokens", json={"name": "my-reader", "scopes": ["read"]}), 201)["token"]
        headers = {"Authorization": f"Bearer {token}"}
        for action in ("settle", "skip", "remind"):
            assert c.post(f"/expected/{late}/{action}", headers=headers).status_code == 403
        assert c.get(f"/expected/{late}", headers=headers).status_code == 200
        assert _row(late).status == "expected"


# ---------------------------------------------------------------------------
# Any sequence of actions (guardrail 3: ledger invariants get a property test)
# ---------------------------------------------------------------------------

# What a person can do to one late row, drawn at random. The amounts are
# whole cents as strings; the dates are days from the ledger day.
_ACTIONS = st.lists(
    st.one_of(
        st.just(("remind",)),
        st.tuples(st.just("reschedule"), st.integers(-3, 10)),
        st.tuples(st.just("settle"), st.integers(1, 99_999), st.integers(-5, 0)),
        st.just(("skip",)),
    ),
    min_size=1,
    max_size=6,
)


class TestAnySequenceOfActions:
    @settings(
        max_examples=15, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(actions=_ACTIONS, transfer=st.booleans())
    def test_a_row_stays_balanced_and_is_settled_at_most_once(
        self,
        seeded: TestClient,
        pinned_clock: PinnedClock,
        actions: list[tuple[Any, ...]],
        transfer: bool,
    ) -> None:
        c = seeded
        schedule = _monthly(
            c,
            pinned_clock,
            account=WALLET,
            amount="-20.00",
            counterparty=ENVELOPE if transfer else None,
        )
        late = schedule["late"]
        others = {
            i["transaction_id"]: (i["date"], i["occurrence_date"])
            for i in schedule["instances"]
            if i["transaction_id"] != late
        }

        def shape() -> tuple[Any, ...]:
            row = _row(late)
            return (
                row.status,
                row.date,
                row.occurrence_date,
                row.remind_on,
                sorted((str(p.account_id), Decimal(p.amount)) for p in row.postings),
            )

        settled = False
        for action in actions:
            before = shape()
            if action[0] == "remind":
                resp = c.post(f"/expected/{late}/remind")
            elif action[0] == "reschedule":
                moved = today() + timedelta(days=action[1])
                resp = c.post(f"/expected/{late}/reschedule", json={"date": moved.isoformat()})
            elif action[0] == "settle":
                amount = -Decimal(action[1]) / 100
                paid = today() + timedelta(days=action[2])
                resp = c.post(
                    f"/expected/{late}/settle",
                    json={"amount": str(amount), "date": paid.isoformat()},
                )
            else:
                resp = c.post(f"/expected/{late}/skip")
            after = shape()
            row = _row(late)
            # Balanced, whatever happened (both legs of a transfer together).
            assert sum(Decimal(p.amount) for p in row.postings) == 0
            assert len(row.postings) == 2
            # The slot the rule made is the row's for good.
            assert after[2] == schedule["due"]
            if settled:
                # Settled once: every later request changes nothing and says so.
                assert resp.status_code == 409, (action, resp.text)
                assert after == before
                continue
            assert resp.status_code == 200, (action, resp.text)
            if action[0] == "remind":
                # Only the reminder: date, slot, status and postings as before.
                assert (after[:3], after[4]) == (before[:3], before[4])
            elif action[0] == "reschedule":
                assert (after[0], after[4]) == ("expected", before[4])
            elif action[0] == "settle":
                assert after[0] == "posted"
                assert {amount for _, amount in after[4]} == {
                    -Decimal(action[1]) / 100,
                    Decimal(action[1]) / 100,
                }
                settled = True
            else:
                assert after[0] == "void"
                settled = True
            # No other occurrence of the series moved.
            live = {
                i["transaction_id"]: (i["date"], i["occurrence_date"])
                for i in _ok(c.get(f"/schedules/{schedule['id']}"))["instances"]
            }
            assert {k: live[k] for k in others if k in live} == {
                k: v for k, v in others.items() if k in live
            }
            assert set(others) <= set(live)
