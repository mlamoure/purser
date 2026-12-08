"""Hand entries waiting for the bank (#824): `GET /transactions?status=hand_entered`.

A person (or an agent) enters a row ahead of the bank as `expected` with no
schedule; the matching engine settles it against the bank's row (§5). The
register lists such rows with its pending and posted ones, and alone, through
the `hand_entered` status value. Schedule instances are not hand entries, and
`status=expected` keeps its meaning (every open expected row).
"""

from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import PinnedClock, today
from tests.test_matching import _imported


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in [
        ("Checking", "checking", "assets.checking"),
        ("Savings", "savings", "assets.savings"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    resp = admin_client.post(
        "/categories",
        json={"name": "Utilities", "type": "category_expense", "path": "expenses.utilities"},
    )
    assert resp.status_code == 201, resp.text


def _agent_headers(client: TestClient) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _flat(
    client: TestClient,
    amount: str,
    status: str,
    payee: str,
    days: int = 0,
    headers: dict[str, str] | None = None,
    category: str = "expenses.utilities",
) -> str:
    resp = client.post(
        "/transactions",
        headers=headers or {},
        json={
            "account": "assets.checking",
            "category": category,
            "amount": amount,
            "date": (today() + timedelta(days=days)).isoformat(),
            "payee": payee,
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    tx_id: str = resp.json()["id"]
    return tx_id


def _schedule_instance(client: TestClient) -> str:
    schedule = client.post(
        "/schedules",
        json={
            "name": "Water Bill",
            "account": "assets.checking",
            "category": "expenses.utilities",
            "rrule": "FREQ=MONTHLY",
            "amount": "-40.00",
            "payee": "Water Bill",
        },
    )
    assert schedule.status_code == 201, schedule.text
    instance = client.get(f"/schedules/{schedule.json()['id']}").json()["instances"][0]
    tx_id: str = instance["transaction_id"]
    return tx_id


def _ids(client: TestClient, statuses: list[str] | None, account: str = "assets.checking") -> set:
    params: dict = {"account": account, "limit": 200}
    if statuses is not None:
        params["status"] = statuses
    resp = client.get("/transactions", params=params)
    assert resp.status_code == 200, resp.text
    return {row["id"] for row in resp.json()["items"]}


def _balances(client: TestClient) -> dict[str, Decimal]:
    return {
        a["path"]: Decimal(a["balance"])
        for a in client.get("/accounts", params={"include_balances": True}).json()
        if a["path"] in ("assets.checking", "assets.savings")
    }


def _auto_link() -> dict[str, int]:
    """The transfer auto-link pass every import runs after it lands rows."""
    from purser import db, transfers

    with db.get_sessionmaker()() as session:
        stats = transfers.auto_link_pass(session)
        session.commit()
    return stats


class TestHandEnteredFilter:
    def test_with_pending_and_posted_and_alone(self, seeded: None, client: TestClient) -> None:
        posted = _flat(client, "-12.00", "posted", "Corner Cafe")
        pending = _flat(client, "-30.00", "pending", "Hardware Store")
        entered = _flat(client, "-55.00", "expected", "Book Shop", days=1)
        instance = _schedule_instance(client)

        # The default register leaves every expected row out.
        assert _ids(client, None) == {posted, pending}
        # The register with its hand entries: schedule instances stay out.
        assert _ids(client, ["pending", "posted", "hand_entered"]) == {posted, pending, entered}
        # The hand entries alone.
        assert _ids(client, ["hand_entered"]) == {entered}
        # "Expected (upcoming)" keeps its meaning: every open expected row.
        assert {entered, instance} <= _ids(client, ["expected"])
        assert _ids(client, ["expected", "hand_entered"]) == _ids(client, ["expected"])

    def test_hand_entry_has_no_balance(self, seeded: None, client: TestClient) -> None:
        _flat(client, "-12.00", "posted", "Corner Cafe")
        entered = _flat(client, "-55.00", "expected", "Book Shop")
        rows = client.get(
            "/transactions",
            params={"account": "assets.checking", "status": ["posted", "hand_entered"]},
        ).json()["items"]
        row = next(r for r in rows if r["id"] == entered)
        assert row["status"] == "expected"
        assert row["schedule_id"] is None
        assert row["balance"] is None
        assert row["needs_review"] is False

    def test_a_matched_hand_entry_leaves_the_filter(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The engine settles a hand entry with no schedule against the bank's
        row: the entry is voided under it, and the filter no longer lists it."""
        entered = _flat(client, "-55.00", "expected", "Book Shop")
        bank = _imported(
            client, migrated_engine, "assets.checking", "-55.00", today(), payee="BOOK SHOP"
        )
        assert _ids(client, ["hand_entered"]) == {entered}

        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1
        detail = client.get(f"/transactions/{entered}").json()
        assert detail["status"] == "void"
        assert detail["superseded_by"] == bank
        assert _ids(client, ["hand_entered"]) == set()
        # The posted bank row took the entry's category through a correction
        # (decision 177): the register lists the replacement that carries it.
        (row,) = _ids(client, ["pending", "posted", "hand_entered"])
        head = client.get(f"/transactions/{row}").json()
        assert head["category_path"] == "expenses.utilities"
        assert head["reverses_id"] is not None


class TestExpectedTransfer:
    def test_transfer_route_takes_expected_and_a_payee(
        self, seeded: None, client: TestClient
    ) -> None:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.checking",
                "to_account": "assets.savings",
                "amount": "200.00",
                "date": today().isoformat(),
                "payee": "Monthly savings",
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        detail = resp.json()
        assert detail["status"] == "expected"
        assert detail["payee"] == "Monthly savings"
        assert detail["is_transfer"] is True
        # A hand entry on both of its accounts, from each side.
        for account, amount in [("assets.checking", "-200.00"), ("assets.savings", "200.00")]:
            rows = client.get(
                "/transactions", params={"account": account, "status": ["hand_entered"]}
            ).json()["items"]
            assert [r["id"] for r in rows] == [detail["id"]]
            assert Decimal(rows[0]["amount"]) == Decimal(amount)
        # Not in either balance until the bank's row settles it.
        for path in ["assets.checking", "assets.savings"]:
            account = next(
                a
                for a in client.get("/accounts", params={"include_balances": True}).json()
                if a["path"] == path
            )
            assert Decimal(account["balance"]) == 0

    def test_expected_transfer_is_settled_by_the_bank_row(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.checking",
                "to_account": "assets.savings",
                "amount": "80.00",
                "date": today().isoformat(),
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        entered = resp.json()["id"]
        _imported(
            client, migrated_engine, "assets.checking", "-80.00", today(), "TRANSFER TO SAVINGS"
        )
        client.post("/matching/run")
        assert client.get(f"/transactions/{entered}").json()["status"] == "void"
        assert _ids(client, ["hand_entered"]) == set()
        # The bank row on the fed side is all the ledger has: Savings, which has
        # no feed, never gets its side. This is why the register refuses a
        # transfer with a feed on one side only (#824 review): a person waits
        # for the bank's row and makes it the transfer instead.
        assert _balances(client) == {
            "assets.checking": Decimal("-80.00"),
            "assets.savings": Decimal("0"),
        }

    @pytest.mark.parametrize("order", ["together", "checking_first", "savings_first"])
    def test_expected_transfer_with_both_sides_fed_keeps_both_sides(
        self, seeded: None, client: TestClient, migrated_engine: Engine, order: str
    ) -> None:
        """Both accounts have a feed: each bank reports its side, the import's
        auto-link pass merges them into one transfer, and the matcher settles
        the hand entry against it (or against the first side, the settlement
        then following that row into the merge). Either way both balances move."""
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.checking",
                "to_account": "assets.savings",
                "amount": "80.00",
                "date": today().isoformat(),
                "payee": "Monthly savings",
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        entered = resp.json()["id"]

        def checking() -> None:
            _imported(
                client,
                migrated_engine,
                "assets.checking",
                "-80.00",
                today(),
                "TRANSFER TO SAVINGS",
            )

        def savings() -> None:
            _imported(
                client,
                migrated_engine,
                "assets.savings",
                "80.00",
                today() + timedelta(days=1),
                "TRANSFER FROM CHECKING",
            )

        if order == "together":
            checking()
            savings()
            _auto_link()
            client.post("/matching/run")
        else:
            first, second = (
                (checking, savings) if order == "checking_first" else (savings, checking)
            )
            first()
            _auto_link()
            client.post("/matching/run")
            second()
            _auto_link()
            client.post("/matching/run")

        detail = client.get(f"/transactions/{entered}").json()
        assert detail["status"] == "void"
        assert _ids(client, ["hand_entered"]) == set()
        assert _ids(client, ["hand_entered"], account="assets.savings") == set()
        assert _balances(client) == {
            "assets.checking": Decimal("-80.00"),
            "assets.savings": Decimal("80.00"),
        }
        # One transfer carries both sides; no one-sided row is left over.
        for path in ("assets.checking", "assets.savings"):
            rows = client.get("/transactions", params={"account": path}).json()["items"]
            assert len(rows) == 1, rows
            assert rows[0]["is_transfer"] is True

    def test_transfer_route_still_defaults_to_pending(
        self, seeded: None, client: TestClient
    ) -> None:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.checking",
                "to_account": "assets.savings",
                "amount": "5.00",
                "date": today().isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["status"] == "pending"
        assert resp.json()["payee"] is None


def _match_id(client: TestClient, expected_id: str) -> str:
    detail = client.get(f"/transactions/{expected_id}").json()
    assert detail["status"] == "void", detail
    from sqlalchemy import text

    from purser import db

    with db.get_sessionmaker()() as session:
        return str(
            session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": expected_id},
            ).scalar_one()
        )


class TestOnlyPeopleAndAgentsEnterByHand:
    """#824 review item 4: ``hand_entered`` (and the register's tag) means an
    expected row a person or an agent entered. A manual import's uncleared
    row (origin import) is a plain expected row, still under ``expected``.
    The copy an undone match leaves of a hand entry keeps its origin and
    author (round 2, item 3), so it is still a hand entry."""

    def test_an_uncleared_import_row_is_not_entered_by_hand(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        entered = _flat(client, "-55.00", "expected", "Book Shop")
        uncleared = _imported(
            client,
            migrated_engine,
            "assets.checking",
            "-120.00",
            today(),
            payee="CHECK 1042",
            status="expected",
        )
        assert _ids(client, ["hand_entered"]) == {entered}
        assert {entered, uncleared} <= _ids(client, ["expected"])
        assert uncleared not in _ids(client, ["pending", "posted", "hand_entered"])

    @pytest.mark.parametrize("by", ["human", "agent"])
    def test_the_copy_an_undone_match_leaves_is_still_entered_by_hand(
        self, seeded: None, client: TestClient, migrated_engine: Engine, by: str
    ) -> None:
        headers = _agent_headers(client) if by == "agent" else None
        entered = _flat(client, "-55.00", "expected", "Book Shop", headers=headers)
        _imported(client, migrated_engine, "assets.checking", "-55.00", today(), payee="BOOK SHOP")
        assert client.post("/matching/run").json()["auto_matched"] == 1
        resp = client.post(f"/matching/{_match_id(client, entered)}/unmatch")
        assert resp.status_code == 200, resp.text
        copy = client.get(f"/transactions/{resp.json()['recreated_expected_id']}").json()
        assert copy["origin"] == by
        assert _ids(client, ["hand_entered"]) == {copy["id"]}
        from sqlalchemy import text

        with migrated_engine.begin() as conn:
            authors = conn.execute(
                text("SELECT id, created_by FROM transactions WHERE id IN (:a, :b)"),
                {"a": entered, "b": copy["id"]},
            ).all()
        assert len({created_by for _, created_by in authors}) == 1  # the entry's author

    def test_the_copy_of_an_uncleared_import_row_is_origin_system(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        uncleared = _imported(
            client,
            migrated_engine,
            "assets.checking",
            "-120.00",
            today(),
            payee="CHECK 1042",
            status="expected",
        )
        bank = _imported(
            client, migrated_engine, "assets.checking", "-120.00", today(), payee="CHECK 1042"
        )
        resp = client.post("/matching/match", json={"expected_id": uncleared, "posted_id": bank})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"/matching/{_match_id(client, uncleared)}/unmatch")
        assert resp.status_code == 200, resp.text
        copy = client.get(f"/transactions/{resp.json()['recreated_expected_id']}").json()
        assert copy["origin"] == "system"
        assert _ids(client, ["hand_entered"]) == set()


LATE_TYPES = ("late_bills", "unmatched_entries")


def _late_ids(client: TestClient) -> tuple[set[str], int, set[str]]:
    """The three readers of a late row: the unmatched report's ``late``
    rows, the summary's counts and the Needs attention picture's items, for
    the two types a late row is listed under (#1188, decision 232: a late
    bill, or an unmatched entry when it was recorded after the fact)."""
    from purser import attention, db

    rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    listed = {r["transaction_id"] for r in rows if r["late"] and not r["has_proposed_match"]}
    summary = client.get("/attention/summary").json()
    count = sum(t["count"] for t in summary["types"] if t["key"] in LATE_TYPES)
    with db.get_sessionmaker()() as session:
        picture = attention.picture(session, limit=10)
    groups = [g for g in picture["groups"] if g["key"] in LATE_TYPES]
    items = {i["id"] for g in groups for i in g["items"]}
    return listed, count, items


def _listed_under(client: TestClient, tx_id: str) -> str | None:
    rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    return next(r["attention"] for r in rows if r["transaction_id"] == tx_id)


def _emit_late() -> set[str]:
    """Run the daily bill.late step; the transaction ids it emitted for."""
    from sqlalchemy import select

    from purser import db, webhooks
    from purser.models import Event

    with db.get_sessionmaker()() as session:
        webhooks.emit_late_bills(session)
        session.commit()
        return {
            str(e)
            for e in session.execute(
                select(Event.entity_id).where(Event.type == "bill.late")
            ).scalars()
        }


class TestAHandEntryWaitsForTheBank:
    """#824: a hand entry recorded after the fact (dated on or before the day
    it was entered) is not a late bill until its date is further back than
    the household's entry match window plus 2 days (round 2, item 3;
    decision 222): a bank row dated
    at the window's edge still settles it but reaches the feed later. An
    entry dated ahead of the day it was entered (a bill recorded ahead), a
    schedule's instance and an uncleared import row are late from the next
    day. The count, the Needs attention list and bill.late agree."""

    def test_the_wait_is_the_window_plus_two_days(self, admin_client: TestClient) -> None:
        from purser import hand_entries
        from purser.core.matching import ENTRY_MATCH_DEFAULT_DAYS

        assert ENTRY_MATCH_DEFAULT_DAYS == 5
        assert hand_entries.grace_days() == ENTRY_MATCH_DEFAULT_DAYS + 2

    def test_inside_the_wait_a_hand_entry_is_not_late(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import hand_entries

        grace = hand_entries.grace_days()
        yesterday = _flat(client, "-55.00", "expected", "Book Shop", days=-1)
        edge = _flat(client, "-21.00", "expected", "Corner Cafe", days=-grace)
        # Other expected rows past their date are late at once, as before.
        uncleared = _imported(
            client,
            migrated_engine,
            "assets.checking",
            "-120.00",
            today() - timedelta(days=1),
            payee="CHECK 1042",
            status="expected",
        )
        rows = {
            r["transaction_id"]: r
            for r in client.get("/matching/unmatched", params={"direction": "expected"}).json()
        }
        assert rows[yesterday]["aging_days"] == 1 and rows[yesterday]["late"] is False
        assert rows[edge]["aging_days"] == grace and rows[edge]["late"] is False
        assert rows[uncleared]["late"] is True

        listed, count, items = _late_ids(client)
        assert listed == items == {uncleared}
        assert count == 1
        assert _emit_late() == {uncleared}

    def test_past_the_wait_a_hand_entry_is_late(self, seeded: None, client: TestClient) -> None:
        from purser import hand_entries

        grace = hand_entries.grace_days()
        old = _flat(client, "-55.00", "expected", "Book Shop", days=-(grace + 1))
        _flat(client, "-21.00", "expected", "Corner Cafe", days=-grace)
        listed, count, items = _late_ids(client)
        assert listed == items == {old}
        # Recorded after the fact: an unmatched entry, not a bill (#1188).
        assert _listed_under(client, old) == "unmatched_entry"
        assert count == 1
        assert _emit_late() == {old}

    def test_a_bill_recorded_ahead_is_late_the_day_after_its_date(
        self, seeded: None, client: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """An entry dated after the day it was entered is a bill recorded
        ahead (the bills-and-card-statements skill tells agents to do this):
        no bank row is overdue for it until its date, so it is late from the
        day after, with no wait. One entered after the fact (dated the day it
        was entered) still waits. ``created_at`` is Postgres ``now()``, not the
        pinned clock, so both are entered before the clock moves."""
        ahead = _flat(client, "-80.00", "expected", "Water Works", days=3)
        same_day = _flat(client, "-21.00", "expected", "Corner Cafe")
        pinned_clock.advance(timedelta(days=3))
        assert _late_ids(client)[0] == set()  # on its date: not late yet
        pinned_clock.advance(timedelta(days=1))
        listed, count, items = _late_ids(client)
        assert listed == items == {ahead}
        assert count == 1
        # Planned ahead by hand: a bill like any scheduled one (#1188).
        assert _listed_under(client, ahead) == "late_bill"
        assert _emit_late() == {ahead}
        rows = {
            r["transaction_id"]: r
            for r in client.get("/matching/unmatched", params={"direction": "expected"}).json()
        }
        assert rows[ahead]["late"] is True and rows[same_day]["late"] is False

    def test_the_copy_an_undone_match_leaves_still_waits(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A reopened hand entry keeps its origin (round 2, item 3), so the
        wait still applies to it: it is not late the day after its date."""
        entered = _flat(client, "-55.00", "expected", "Book Shop", days=-2)
        _imported(client, migrated_engine, "assets.checking", "-55.00", today(), payee="BOOK SHOP")
        assert client.post("/matching/run").json()["auto_matched"] == 1
        resp = client.post(f"/matching/{_match_id(client, entered)}/unmatch")
        copy = resp.json()["recreated_expected_id"]
        assert _ids(client, ["hand_entered"]) == {copy}
        listed, count, items = _late_ids(client)
        assert copy not in listed and copy not in items and count == 0
        assert copy not in _emit_late()

    def test_a_schedule_instance_is_late_the_next_day(
        self, seeded: None, client: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
    ) -> None:
        """A schedule's instance keeps today's rule: late once its date has
        passed, with no grace."""
        instance = _schedule_instance(client)
        detail = client.get(f"/transactions/{instance}").json()
        due = date_type.fromisoformat(detail["date"])
        listed, count, _ = _late_ids(client)
        assert instance not in listed
        # The day after it was due.
        pinned_clock.advance((due - today()) + timedelta(days=1))
        listed, count, items = _late_ids(client)
        assert instance in listed and instance in items
        assert count == len(listed)
        assert instance in _emit_late()


class TestWhatTheMatcherDoesWithAHandEntry:
    """What the matcher does with a hand entry against a bank row in the
    bank's own words, a day or two later (decision 222): the entry fits a
    bank row of exactly its amount inside the entry match window, and the
    payee plays no part, so an entry with no payee settles as one with a
    payee does. (#824 pinned the earlier score here, under which the payee
    was what got an entry settled.)"""

    BANK_TEXT = "POS DEBIT BOOKSHOP #123 SPRINGFIELD"

    def _unmatched(self, client: TestClient, tx_id: str) -> dict:
        rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        row: dict = next(r for r in rows if r["transaction_id"] == tx_id)
        return row

    @pytest.mark.parametrize("lag", [0, 1, 2])
    def test_the_bank_s_own_words_do_not_keep_it_from_settling(
        self, seeded: None, client: TestClient, migrated_engine: Engine, lag: int
    ) -> None:
        entered = _flat(client, "-55.00", "expected", "Book Shop", days=-lag)
        bank = _imported(
            client, migrated_engine, "assets.checking", "-55.00", today(), payee=self.BANK_TEXT
        )
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1 and stats["proposed"] == 0
        assert client.get(f"/transactions/{entered}").json()["superseded_by"] == bank

    def test_with_the_bank_s_own_name_it_settles_on_its_own_after_a_lag(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        entered = _flat(client, "-55.00", "expected", "Book Shop", days=-2)
        bank = _imported(
            client, migrated_engine, "assets.checking", "-55.00", today(), payee="BOOK SHOP"
        )
        assert client.post("/matching/run").json()["auto_matched"] == 1
        assert client.get(f"/transactions/{entered}").json()["superseded_by"] == bank

    def _no_payee(self, client: TestClient, days: int) -> str:
        resp = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.utilities",
                "amount": "-55.00",
                "date": (today() + timedelta(days=days)).isoformat(),
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        tx_id: str = resp.json()["id"]
        return tx_id

    @pytest.mark.parametrize("lag", [0, 1, 2])
    def test_without_a_payee_it_settles_the_same_way(
        self, seeded: None, client: TestClient, migrated_engine: Engine, lag: int
    ) -> None:
        entered = self._no_payee(client, -lag)
        bank = _imported(
            client, migrated_engine, "assets.checking", "-55.00", today(), payee=self.BANK_TEXT
        )
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1 and stats["proposed"] == 0
        assert client.get(f"/transactions/{entered}").json()["superseded_by"] == bank

    def test_under_recommend_it_waits_as_a_proposal_to_accept(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        entered = self._no_payee(client, -1)
        bank = _imported(
            client, migrated_engine, "assets.checking", "-55.00", today(), payee=self.BANK_TEXT
        )
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 1
        row = self._unmatched(client, entered)
        assert row["has_proposed_match"] is True
        assert row["proposed_posted_id"] == bank
        # Accepting the proposal settles the entry under the bank row.
        resp = client.post(f"/matching/{row['proposal_id']}/confirm")
        assert resp.status_code == 200, resp.text
        assert client.get(f"/transactions/{entered}").json()["superseded_by"] == bank

    def test_another_amount_finds_nothing(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        entered = _flat(client, "-55.00", "expected", "Book Shop")
        _imported(client, migrated_engine, "assets.checking", "-55.10", today(), payee="BOOK SHOP")
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0
        assert self._unmatched(client, entered)["has_proposed_match"] is False
        assert client.get(f"/transactions/{entered}").json()["status"] == "expected"


# The prose that states the late wait in numbers (docs, served skills, MCP
# tool descriptions) cannot read the constants; this fails when one changes
# without the text (#824 round 3). Text built in code derives them instead.
# Since decision 222 the wait follows a setting: the prose states the default
# (the entry match window's default plus the lag).
_LATE_WAIT_PROSE: dict[str, tuple[str, ...]] = {
    "docs/src/content/docs/explanation/matching.md": (
        "window ({window} days) plus {lag} more days",
    ),
    "docs/src/content/docs/how-to/suggestions.md": (
        "waits {grace} days first",
        "more than {grace} days back (the entry match window, {window} days unless you changed "
        "it, plus {lag} days",
    ),
    "docs/src/content/docs/how-to/schedules-and-bills.md": (
        "more than {grace} days back (the entry match window, {window} days unless you changed "
        "it, plus {lag} days",
    ),
    "docs/src/content/docs/reference/events-webhooks.md": (
        "waits {grace} days past its date first: the entry match window ({window} days unless "
        "you changed it in Settings) plus {lag} days",
        "{grace} days past it",
    ),
    "purser/skills/weekly-review/SKILL.md": ("only {grace} days past it",),
    "purser/skills/bills-and-card-statements/SKILL.md": ("more than {grace} days back",),
}


def test_the_late_wait_s_numbers_in_prose_follow_the_constants() -> None:
    import inspect
    from pathlib import Path

    from purser import hand_entries
    from purser.core import matching as core_matching
    from purser.mcp import tools_attention, tools_read

    numbers = {
        "grace": core_matching.ENTRY_MATCH_DEFAULT_DAYS + hand_entries.HAND_ENTRY_LAG_DAYS,
        "window": core_matching.ENTRY_MATCH_DEFAULT_DAYS,
        "lag": hand_entries.HAND_ENTRY_LAG_DAYS,
    }
    root = Path(__file__).resolve().parent.parent
    texts = {path: (root / path).read_text() for path in _LATE_WAIT_PROSE}
    phrases = dict(_LATE_WAIT_PROSE)
    for tool, phrase in (
        (
            tools_attention.needs_attention,
            "only the entry match window plus {lag} days past it ({grace} by default)",
        ),
        (
            tools_read.list_unmatched,
            "the household's entry match window, {window} days unless changed, plus {lag}",
        ),
    ):
        texts[tool.__name__] = inspect.getdoc(tool) or ""
        phrases[tool.__name__] = (phrase,)
    for where, wanted in phrases.items():
        flat = " ".join(texts[where].split())
        for phrase in wanted:
            assert phrase.format(**numbers) in flat, (where, phrase.format(**numbers))
