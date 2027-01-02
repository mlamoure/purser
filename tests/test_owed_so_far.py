# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Card payments sized from what is owed so far (#1675), and how far ahead
scheduled transactions are created (#1674)."""

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

import purser.clock
from purser import due_entries
from purser import schedules as schedules_service
from purser.core import cycles as core_cycles
from purser.db import get_sessionmaker
from purser.feed import service as feed_service
from tests.conftest import today
from tests.test_schedules import _import_row, seeded, with_card  # noqa: F401 (fixture re-export)
from tests.test_statement_cycle import (
    _account,
    _charge,
    _close_day,
    _last_close,
    _pay,
    _payment_schedule,
    _set_close_day,
    _upcoming,
)

D = Decimal


@pytest.fixture
def travel(monkeypatch: pytest.MonkeyPatch) -> Callable[[date], None]:
    """Move the pinned clock forward to a day."""

    def to(day: date) -> None:
        moved = purser.clock._utc_now() + (day - today())
        monkeypatch.setattr(purser.clock, "_utc_now", lambda: moved)

    return to


def _so_far(client: TestClient, **extra: object) -> str:
    _set_close_day(client, _close_day())
    return _payment_schedule(client, payment_amount="cycle_to_date", **extra)


def _day(client: TestClient) -> int:
    return int(_account(client, "liabilities.card")["statement_close_day"])


def _nightly(client: TestClient) -> None:
    assert client.post("/schedules/materialize").status_code == 200


def _figures(client: TestClient, sid: str) -> list[tuple[str, Decimal]]:
    return [(i["basis"], D(i["amount"])) for i in _upcoming(client, sid)]


def _forecast(client: TestClient, days: int = 120) -> list[tuple[str, Decimal]]:
    body = client.get("/forecast", params={"account": "assets.checking", "days": days}).json()
    return [(e["basis"], D(e["amount"])) for day in body["days"] for e in day["events"]]


class TestOwedSoFar:
    def test_the_next_payment_is_what_is_owed_with_no_projection(
        self, with_card: None, client: TestClient
    ) -> None:
        # Steady past spending, so a projection would add to the open cycle.
        for months in (3, 2, 1):
            _charge(client, "-300.00", _last_close() - timedelta(days=30 * months))
        _pay(client, "900.00", _last_close() - timedelta(days=20))
        _charge(client, "-250.00", _last_close())
        _charge(client, "-40.00", today())
        sid = _so_far(client)
        detail = client.get(f"/schedules/{sid}").json()
        assert (detail["payment_amount"], detail["later_estimate"]) == ("cycle_to_date", "none")
        expected = [("statement_close", D("-250")), ("cycle_to_date", D("-40"))]
        assert _figures(client, sid) == expected
        # Nothing later: not as a row, not in the forecast.
        assert _forecast(client, 365) == expected

    def test_it_follows_every_change_and_goes_while_nothing_is_owed(
        self, with_card: None, client: TestClient
    ) -> None:
        sid = _so_far(client)
        assert _figures(client, sid) == [] and _forecast(client) == []

        def check(owed: str | None) -> None:
            _nightly(client)
            figures = [] if owed is None else [("cycle_to_date", D(owed))]
            assert _figures(client, sid) == figures
            assert _forecast(client) == figures

        _charge(client, "-40.00", today())
        check("-40")
        _charge(client, "-0.25", today())  # far below the 5 percent of a projection
        check("-40.25")
        _pay(client, "30.25", today())  # paid early: not planned to be paid again
        check("-10")
        _charge(client, "15.00", today())  # a refund for more than is owed
        check(None)
        _charge(client, "-25.00", today())
        check("-20")

    def test_a_month_with_nothing_owed_enters_nothing(
        self,
        with_card: None,
        client: TestClient,
        travel: Callable[[date], None],
    ) -> None:
        _charge(client, "-40.00", today())
        sid = _so_far(client)
        [slot] = _upcoming(client, sid)
        _charge(client, "40.00", today())  # returned, before any nightly run
        travel(date.fromisoformat(slot["date"]))
        due_entries.run_job()
        assert client.get(f"/schedules/{sid}").json()["instances"] == []
        rows = client.get("/transactions", params={"account": "assets.checking"}).json()
        assert [t for t in rows["items"] if t["status"] in ("expected", "pending")] == []

    def test_a_paid_statement_waits_for_the_other_side_near_its_date(
        self,
        with_card: None,
        client: TestClient,
        travel: Callable[[date], None],
    ) -> None:
        """The card's side of the scheduled payment can post before the paying
        account's: the planned payment stays for it. Paid well before its
        date, it is not the scheduled payment, and the plan goes."""
        _charge(client, "-300.00", _last_close())
        sid = _so_far(client)
        [slot] = _upcoming(client, sid)
        travel(date.fromisoformat(slot["date"]) - timedelta(days=2))
        _charge(client, "300.00", today())
        _nightly(client)
        assert [i["transaction_id"] for i in _upcoming(client, sid)] == [slot["transaction_id"]]

    def test_a_statement_paid_early_is_not_planned_again(
        self, with_card: None, client: TestClient
    ) -> None:
        _charge(client, "-300.00", _last_close())
        sid = _so_far(client)
        [slot] = _upcoming(client, sid)
        assert date.fromisoformat(slot["date"]) - today() > timedelta(days=5)
        _pay(client, "300.00", today())
        _nightly(client)
        assert _upcoming(client, sid) == []

    def test_an_amount_the_person_set_stays(self, with_card: None, client: TestClient) -> None:
        _charge(client, "-40.00", today())
        sid = _so_far(client)
        [slot] = _upcoming(client, sid)
        resp = client.patch(f"/transactions/{slot['transaction_id']}", json={"amount": "-55.00"})
        assert resp.status_code == 200, resp.text
        _charge(client, "40.00", today())
        _nightly(client)
        assert _figures(client, sid) == [("override", D("-55"))]

    def test_a_sync_refreshes_it_without_the_nightly_run(
        self, with_card: None, client: TestClient
    ) -> None:
        sid = _so_far(client)
        _charge(client, "-40.00", today())
        with get_sessionmaker()() as session:
            assert schedules_service.refresh_owed_so_far(session) == 1
            session.commit()
        assert _figures(client, sid) == [("cycle_to_date", D("-40"))]

    def test_no_later_estimate_also_works_with_a_projection(
        self, with_card: None, client: TestClient
    ) -> None:
        _charge(client, "-300.00", _last_close())
        _set_close_day(client, _close_day())
        sid = _payment_schedule(client, payment_amount="statement_balance", later_estimate="none")
        assert {basis for basis, _ in _forecast(client, 365)} <= {
            "statement_close",
            "cycle_projection",
        }
        assert _figures(client, sid)[0] == ("statement_close", D("-300"))

    def test_switching_an_existing_schedule_drops_what_it_no_longer_plans(
        self, with_card: None, client: TestClient
    ) -> None:
        _charge(client, "-300.00", _last_close())
        _pay(client, "300.00", today())
        _set_close_day(client, _close_day())
        sid = _payment_schedule(
            client, payment_amount="current_balance", later_estimate="fixed", amount="-90.00"
        )
        assert _upcoming(client, sid)
        resp = client.patch(
            f"/schedules/{sid}",
            json={"payment_amount": "cycle_to_date", "later_estimate": "none"},
        )
        assert resp.status_code == 200, resp.text
        assert _upcoming(client, sid) == []

    def test_the_next_payment_stays_while_this_one_is_pending(
        self,
        with_card: None,
        client: TestClient,
        travel: Callable[[date], None],
    ) -> None:
        """The card's balance already shows the entered payment: it is not
        taken off the next one as well."""
        _charge(client, "-300.00", _last_close())
        _charge(client, "-40.00", today())
        sid = _so_far(client, autopost_policy="auto_post")
        first = _upcoming(client, sid)[0]
        travel(date.fromisoformat(first["date"]))
        due_entries.run_job()
        _nightly(client)
        assert client.get(f"/transactions/{first['transaction_id']}").json()["status"] == "pending"
        assert _forecast(client) == [("cycle_to_date", D("-40"))]

    def test_the_next_payment_stays_while_the_bank_row_is_pending(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
    ) -> None:
        _charge(client, "-300.00", _last_close())
        _charge(client, "-40.00", today())
        sid = _so_far(client)
        first = _upcoming(client, sid)[0]
        travel(date.fromisoformat(first["date"]) - timedelta(days=1))
        for path, amount in (("assets.checking", "-300.00"), ("liabilities.card", "300.00")):
            _import_row(
                migrated_engine,
                account_path=path,
                amount=amount,
                on=today(),
                payee="Example Card",
                description="AUTOPAY",
                status="pending",
            )
        feed_service.after_sync()
        assert ("cycle_to_date", D("-40")) in _forecast(client)

    def test_a_skipped_payment_is_owed_with_the_next(
        self, with_card: None, client: TestClient
    ) -> None:
        _charge(client, "-300.00", _last_close())
        _charge(client, "-40.00", today())
        sid = _so_far(client)
        first = _upcoming(client, sid)[0]
        assert client.post(f"/expected/{first['transaction_id']}/skip").status_code == 200
        _nightly(client)
        assert _forecast(client) == [("cycle_to_date", D("-340"))]


class TestAPaymentStillPending:
    """A 300.00 statement, 200.00 charged since, and the payment in each state
    it can be in (#1789): what is planned next is the 200.00."""

    NEXT: ClassVar = [("cycle_to_date", D("-200"))]

    @pytest.fixture
    def owing(self, with_card: None, client: TestClient) -> None:
        _charge(client, "-300.00", _last_close())
        _charge(client, "-200.00", today())

    def _bank(self, engine: Engine, status: str, *, sides: int = 2, amount: str = "300.00") -> None:
        rows = (("liabilities.card", amount), ("assets.checking", f"-{amount}"))
        for path, signed in rows[:sides]:
            _import_row(
                engine,
                account_path=path,
                amount=signed,
                on=today(),
                payee="Example Card",
                description="AUTOPAY",
                status=status,
            )

    def _transfer(self, client: TestClient, on: date) -> str:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.checking",
                "to_account": "liabilities.card",
                "amount": "300.00",
                "date": on.isoformat(),
                "status": "pending",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    @pytest.mark.parametrize("paid", ["bank_card_side", "bank_both_sides", "recorded", "ahead"])
    def test_paid_early_and_pending_is_not_planned_again(
        self, owing: None, client: TestClient, migrated_engine: Engine, paid: str
    ) -> None:
        sid = _so_far(client)
        slot = date.fromisoformat(_upcoming(client, sid)[0]["date"])
        assert slot - today() > timedelta(days=5)
        if paid == "recorded":
            self._transfer(client, today())
        elif paid == "ahead":  # recorded today for a day before the due date
            self._transfer(client, today() + timedelta(days=2))
        else:
            self._bank(migrated_engine, "pending", sides=1 if paid == "bank_card_side" else 2)
        feed_service.after_sync()
        _nightly(client)
        assert _figures(client, sid) == self.NEXT
        assert _forecast(client) == self.NEXT

    def test_entered_and_still_pending_when_the_next_statement_closes(
        self, owing: None, client: TestClient, travel: Callable[[date], None]
    ) -> None:
        sid = _so_far(client, autopost_policy="auto_post")
        first = _upcoming(client, sid)[0]
        travel(date.fromisoformat(first["date"]))
        due_entries.run_job()
        travel(core_cycles.closes_through(today() + timedelta(days=31), _day(client), 1)[0])
        travel(today() + timedelta(days=1))
        _charge(client, "-75.00", today())
        _nightly(client)
        assert client.get(f"/transactions/{first['transaction_id']}").json()["status"] == "pending"
        assert _forecast(client) == [("statement_close", D("-200")), ("cycle_to_date", D("-75"))]

    @pytest.mark.parametrize("overdue", [False, True])
    def test_paid_after_the_due_date(
        self, owing: None, client: TestClient, travel: Callable[[date], None], overdue: bool
    ) -> None:
        """Due on a Saturday, paid on the Monday: it still pays this statement."""
        sid = _so_far(client, autopost_policy="wait_for_match")
        slot = date.fromisoformat(_upcoming(client, sid)[0]["date"])
        if overdue:
            travel(slot + timedelta(days=1))
        self._transfer(client, slot + timedelta(days=2))
        _nightly(client)
        assert _figures(client, sid)[-1:] == self.NEXT
        assert ("statement_close", D("-300")) not in _figures(client, sid)

    def test_a_pending_payment_that_goes_away_is_planned_again(
        self, owing: None, client: TestClient
    ) -> None:
        sid = _so_far(client)
        payment = self._transfer(client, today())
        _nightly(client)
        assert _figures(client, sid) == self.NEXT
        resp = client.post(f"/transactions/{payment}/void", json={})
        assert resp.status_code == 200, resp.text
        _nightly(client)
        assert _figures(client, sid) == [("statement_close", D("-300")), *self.NEXT]

    def test_not_paid(self, owing: None, client: TestClient) -> None:
        _so_far(client)
        assert _forecast(client) == [("statement_close", D("-300")), *self.NEXT]

    def test_posted_early(self, owing: None, client: TestClient) -> None:
        _so_far(client)
        _pay(client, "300.00", today())
        _nightly(client)
        assert _forecast(client) == self.NEXT

    @pytest.mark.parametrize("synced", [False, True])
    def test_posted_on_the_due_date(
        self,
        owing: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
        synced: bool,
    ) -> None:
        sid = _so_far(client)
        travel(date.fromisoformat(_upcoming(client, sid)[0]["date"]))
        self._bank(migrated_engine, "posted")
        if synced:
            feed_service.after_sync()
        _nightly(client)
        assert _figures(client, sid)[-1:] == self.NEXT
        assert _forecast(client)[-1:] == self.NEXT

    def test_entered_by_the_schedule(
        self, owing: None, client: TestClient, travel: Callable[[date], None]
    ) -> None:
        sid = _so_far(client, autopost_policy="auto_post")
        travel(date.fromisoformat(_upcoming(client, sid)[0]["date"]))
        due_entries.run_job()
        _nightly(client)
        assert _forecast(client) == self.NEXT

    def test_pending_near_the_due_date_and_proposed(
        self,
        owing: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
    ) -> None:
        sid = _so_far(client)
        first = _upcoming(client, sid)[0]
        travel(date.fromisoformat(first["date"]) - timedelta(days=1))
        self._bank(migrated_engine, "pending")
        feed_service.after_sync()
        _nightly(client)
        live = _upcoming(client, sid)
        assert (live[0]["transaction_id"], D(live[0]["amount"])) == (
            first["transaction_id"],
            D("-300"),
        )
        assert _figures(client, sid)[-1:] == self.NEXT

    @pytest.mark.parametrize("payment_amount", ["statement_balance", "cycle_to_date"])
    @pytest.mark.parametrize(("status", "sides"), [("posted", 1), ("pending", 1), ("pending", 2)])
    def test_a_proposed_payment_does_not_shrink_the_one_it_pays(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
        payment_amount: str,
        status: str,
        sides: int,
    ) -> None:
        """An autopay a little off Purser's figure waits for its answer: the
        occurrence keeps its amount through every pass that resizes it, so the
        difference is the 7.35 it is and nobody is warned."""
        _charge(client, "-417.35", _last_close())
        _charge(client, "-88.20", today())
        _set_close_day(client, _close_day())
        sid = _payment_schedule(client, payment_amount=payment_amount, autopost_policy="auto_post")
        first = _upcoming(client, sid)[0]
        travel(date.fromisoformat(first["date"]) - timedelta(days=1))
        self._bank(migrated_engine, status, sides=sides, amount="410.00")
        feed_service.after_sync()

        def kept() -> None:
            live = _upcoming(client, sid)[0]
            assert (live["transaction_id"], D(live["amount"])) == (
                first["transaction_id"],
                D("-417.35"),
            )

        _nightly(client)
        kept()
        feed_service.after_sync()
        kept()
        # A rule edit and a reset resize it too.
        resp = client.patch(f"/schedules/{sid}", json={"later_window": 5})
        assert resp.status_code == 200, resp.text
        kept()
        resp = client.post(f"/transactions/{first['transaction_id']}/reset-instance")
        assert resp.status_code == 200, resp.text
        kept()
        with migrated_engine.connect() as conn:
            match_id, state = conn.execute(
                text("SELECT id, state FROM matches WHERE state <> 'rejected'")
            ).one()
        assert state == "proposed"
        resp = client.post(f"/matching/{match_id}/confirm")
        assert resp.status_code == 200, resp.text
        with migrated_engine.connect() as conn:
            variance = conn.execute(
                text("SELECT variance FROM matches WHERE id = :m"), {"m": match_id}
            ).scalar_one()
            warned = conn.execute(
                text("SELECT count(*) FROM events WHERE type = 'variance.threshold'")
            ).scalar_one()
        assert (abs(variance), warned) == (D("7.35"), 0)

    def test_the_next_payment_entered_ahead_leaves_the_statement_due(
        self, owing: None, client: TestClient
    ) -> None:
        """Money dated after a statement is due does not pay that statement."""
        sid = _so_far(client)
        second = _upcoming(client, sid)[1]
        resp = client.post(f"/expected/{second['transaction_id']}/enter")
        assert resp.status_code == 200, resp.text
        _nightly(client)
        assert _forecast(client)[0] == ("statement_close", D("-300"))

    @pytest.mark.parametrize("before_close", [False, True])
    @pytest.mark.parametrize("status", ["posted", "pending"])
    def test_a_refund_counts_alike_pending_or_posted(
        self, owing: None, client: TestClient, status: str, before_close: bool
    ) -> None:
        """More than was charged since, so leaving it out would plan to pay
        300.00 on a card that owes 250.00."""
        _so_far(client)
        on = _last_close() - timedelta(days=1) if before_close else today()
        _charge(client, "250.00", on, status=status)
        _nightly(client)
        assert _forecast(client) == [("statement_close", D("-50")), *self.NEXT]

    def test_the_statement_plan_and_the_card_page(self, owing: None, client: TestClient) -> None:
        """The same for a payment sized from the statement. The statements
        themselves leave pending transactions out, as the bank's do."""
        _set_close_day(client, _close_day())
        sid = _payment_schedule(client, payment_amount="statement_balance")
        card = _account(client, "liabilities.card")["id"]
        before = client.get(f"/accounts/{card}/statement-cycle").json()
        assert [D(s["owed"]) for s in before["statements"]] == [D("300")]
        self._transfer(client, today())
        _nightly(client)
        basis, amount = _figures(client, sid)[-1]
        assert basis == "cycle_projection" and amount <= D("-200")
        assert client.get(f"/accounts/{card}/statement-cycle").json() == before


class TestThePaymentShowsOnOneAccountFirst:
    """A 417.35 statement and 88.20 charged since. The bank shows the payment
    on one account days before the other (#1800): the next payment is what the
    card owes once both have it, before and after the second side comes."""

    PAYING, CARD = "assets.checking", "liabilities.card"

    def _side(
        self,
        engine: Engine,
        path: str,
        amount: str,
        status: str = "pending",
        on: date | None = None,
    ) -> None:
        _import_row(
            engine,
            account_path=path,
            amount=amount if path == self.CARD else f"-{amount}",
            on=on or today(),
            payee="Example Card",
            description="AUTOPAY",
            status=status,
        )
        feed_service.after_sync()

    def _due_tomorrow(
        self, client: TestClient, travel: Callable[[date], None], **extra: object
    ) -> str:
        _charge(client, "-417.35", _last_close())
        _charge(client, "-88.20", today())
        _set_close_day(client, _close_day())
        sid = _payment_schedule(client, **extra)
        travel(date.fromisoformat(_upcoming(client, sid)[0]["date"]) - timedelta(days=1))
        return sid

    def _events(self, client: TestClient) -> list[dict[str, Any]]:
        params: dict[str, str | int] = {"account": self.PAYING, "days": 40}
        days = client.get("/forecast", params=params).json()["days"]
        return [e for day in days for e in day["events"]]

    def _leaving(self, client: TestClient) -> list[Decimal]:
        """Payments the card has and checking has not reported (#1804)."""
        return [D(e["amount"]) for e in self._events(client) if not e["transaction_id"]]

    def _next(self, client: TestClient, sid: str) -> Decimal:
        """The next payment, in the forecast and on the schedule alike."""
        _nightly(client)
        planned = [
            D(e["amount"])
            for e in self._events(client)
            if e["transaction_id"] and e["basis"] != "statement_close"
        ]
        assert planned[0] in [D(i["amount"]) for i in _upcoming(client, sid)]
        return planned[0]

    @pytest.mark.parametrize("policy", ["auto_post", "wait_for_match"])
    @pytest.mark.parametrize("payment_amount", ["statement_balance", "cycle_to_date"])
    @pytest.mark.parametrize("amount", ["417.35", "410.00"])
    @pytest.mark.parametrize("first", [PAYING, CARD])
    def test_the_next_payment_is_the_same_before_and_after(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
        first: str,
        amount: str,
        payment_amount: str,
        policy: str,
    ) -> None:
        sid = self._due_tomorrow(
            client, travel, payment_amount=payment_amount, later_estimate="none",
            autopost_policy=policy,
        )  # fmt: skip
        owed = D(amount) - D("417.35") - D("88.20")  # 410.00 leaves 7.35 owed too
        # Matched on the card first, this payment has still to leave checking.
        matched_on_card = first == self.CARD and policy == "wait_for_match"
        leaving = [-D(amount)] if matched_on_card else []
        self._side(migrated_engine, first, amount)
        assert (self._leaving(client), self._next(client, sid)) == (leaving, owed)
        travel(today() + timedelta(days=3))
        assert (self._leaving(client), self._next(client, sid)) == (leaving, owed)
        self._side(migrated_engine, self.PAYING if first == self.CARD else self.CARD, amount)
        assert (self._leaving(client), self._next(client, sid)) == ([], owed)

    def test_posted_and_paid_from_the_balance_now(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
    ) -> None:
        sid = self._due_tomorrow(
            client, travel, payment_amount="current_balance", later_estimate="fixed", amount="-1.00"
        )
        self._side(migrated_engine, self.PAYING, "417.35", "posted")
        assert self._next(client, sid) == D("-88.20")
        self._side(migrated_engine, self.CARD, "417.35", "posted")
        assert self._next(client, sid) == D("-88.20")

    def test_another_payment_of_the_same_size_is_not_its_other_side(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
    ) -> None:
        """An earlier payment, linked on both accounts, is inside the transfer
        window; the card's side of this one is still to come."""
        _charge(client, "-417.35", _last_close())
        sid = self._due_tomorrow(
            client, travel, payment_amount="cycle_to_date", autopost_policy="auto_post"
        )
        earlier = today() - timedelta(days=4)
        for path in (self.CARD, self.PAYING):
            self._side(migrated_engine, path, "417.35", "posted", on=earlier)
        self._side(migrated_engine, self.PAYING, "417.35")
        assert self._next(client, sid) == D("-88.20")

    @pytest.mark.parametrize("policy", ["auto_post", "wait_for_match"])
    def test_a_payment_whose_other_side_never_comes(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
        policy: str,
    ) -> None:
        """A confirmed one counts for the 5 days of the transfer window, then
        the card's balance is taken as it stands. A proposed one counts while
        the proposal is open."""
        sid = self._due_tomorrow(
            client, travel, payment_amount="cycle_to_date", autopost_policy=policy
        )
        self._side(migrated_engine, self.PAYING, "417.35", "posted")
        travel(today() + timedelta(days=5))
        assert self._next(client, sid) == D("-88.20")
        travel(today() + timedelta(days=1))
        after = D("-88.20") if policy == "auto_post" else D("-505.55")
        assert self._next(client, sid) == after

    def test_no_false_shortfall_warning(
        self,
        with_card: None,
        client: TestClient,
        migrated_engine: Engine,
        travel: Callable[[date], None],
    ) -> None:
        """Checking holds enough for the payment and the 88.20, and not for
        the statement a second time."""
        sid = self._due_tomorrow(client, travel, payment_amount="cycle_to_date")
        self._side(migrated_engine, self.PAYING, "417.35")
        self._next(client, sid)
        checking = _account(client, self.PAYING)
        forecast = client.get("/forecast", params={"account": self.PAYING}).json()
        floor = D(forecast["start_balance"]) - D("100")
        resp = client.patch(f"/accounts/{checking['id']}", json={"min_balance": str(floor)})
        assert resp.status_code == 200, resp.text
        travel(today() + timedelta(days=4))  # the next payment is inside the 30-day scan
        schedules_service.shortfall_scan_job()
        with migrated_engine.connect() as conn:
            warned = conn.execute(
                text("SELECT count(*) FROM events WHERE type = 'forecast.shortfall'")
            ).scalar_one()
        assert warned == 0


class TestScheduleWindow:
    KEY = "schedule_materialize_days"

    def _daily(self, client: TestClient, every: int = 30) -> str:
        resp = client.post(
            "/schedules",
            json={
                "name": "Example Rent",
                "account": "assets.checking",
                "rrule": f"FREQ=DAILY;INTERVAL={every}",
                "dtstart": (today() + timedelta(days=1)).isoformat(),
                "amount_type": "fixed",
                "amount": "-100.00",
                "category": "expenses.housing",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    def _set(self, client: TestClient, days: int) -> None:
        resp = client.put("/config", json={self.KEY: days})
        assert resp.status_code == 200, resp.text
        assert resp.json()["values"][self.KEY] == days

    def test_the_setting_and_its_bounds(self, admin_client: TestClient) -> None:
        assert admin_client.get("/config").json()["values"][self.KEY] == 60
        for bad in (29, 366, 30.5, "x", None):
            assert admin_client.put("/config", json={self.KEY: bad}).status_code == 422, bad

    def test_a_change_takes_effect_at_once_and_keeps_what_was_edited(
        self, seeded: None, client: TestClient
    ) -> None:
        sid = self._daily(client)

        def rows() -> list[dict[str, Any]]:
            return _upcoming(client, sid)

        def forecast() -> Any:
            body = client.get("/forecast", params={"account": "assets.checking", "days": 365})
            return [
                (d["date"], [(e["amount"], e["basis"]) for e in d["events"]])
                for d in body.json()["days"]
            ]

        assert len(rows()) == 2
        before = forecast()
        self._set(client, 365)
        assert len(rows()) == 13
        assert forecast() == before
        # One far occurrence edited, one skipped.
        edited, skipped = rows()[10], rows()[11]
        resp = client.patch(f"/transactions/{edited['transaction_id']}", json={"amount": "-120.00"})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"/expected/{skipped['transaction_id']}/skip")
        assert resp.status_code == 200, resp.text
        self._set(client, 30)
        assert [r["date"] for r in rows()] == [
            (today() + timedelta(days=1)).isoformat(),
            edited["date"],
        ]
        # Longer again: the released ones return, the skipped one does not.
        self._set(client, 365)
        assert len(rows()) == 12
        assert skipped["date"] not in {r["date"] for r in rows()}
        resp = client.delete(f"/config/{self.KEY}")
        assert resp.status_code == 200, resp.text
        assert [r["date"] for r in rows()][-1] == edited["date"] and len(rows()) == 3

    def test_a_shorter_window_keeps_labels_and_annotations(
        self, seeded: None, client: TestClient
    ) -> None:
        sid = self._daily(client)
        self._set(client, 365)
        rows = _upcoming(client, sid)[3:9]
        moved = (date.fromisoformat(rows[3]["date"]) + timedelta(days=3)).isoformat()
        evidence = {
            "state": "estimated",
            "source": "user",
            "note": "Example",
            "as_of": today().isoformat(),
        }

        def edit(row: dict[str, Any], path: str, body: dict[str, Any], put: bool = False) -> None:
            url = path.format(row["transaction_id"])
            resp = client.put(url, json=body) if put else client.patch(url, json=body)
            assert resp.status_code == 200, resp.text

        edit(rows[0], "/transactions/{}/memo", {"memo": "check 1042"}, put=True)
        edit(rows[1], "/transactions/{}", {"payee": "Example Other"})
        certainty = "/schedules/instances/{}/certainty"
        edit(rows[2], certainty, {"amount": {**evidence, "value": "-150.00"}})
        edit(rows[3], certainty, {"date": {**evidence, "value": moved}})
        self._set(client, 30)
        kept = {r["transaction_id"] for r in _upcoming(client, sid)}
        assert kept >= {r["transaction_id"] for r in rows[:4]}
        assert not kept & {r["transaction_id"] for r in rows[4:]}

    def test_a_schedule_that_pays_a_closed_account_stops_nothing(
        self, seeded: None, client: TestClient
    ) -> None:
        sid = self._daily(client)
        savings = client.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        ).json()
        resp = client.post(
            "/schedules",
            json={
                "name": "To savings",
                "account": "assets.checking",
                "counterparty_account": "assets.savings",
                "rrule": "FREQ=MONTHLY",
                "dtstart": (today() + timedelta(days=1)).isoformat(),
                "amount_type": "fixed",
                "amount": "-10.00",
            },
        )
        assert resp.status_code == 201, resp.text
        assert client.post(f"/accounts/{savings['id']}/close", json={}).status_code == 200
        self._set(client, 365)
        assert len(_upcoming(client, sid)) == 13
