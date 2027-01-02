"""Chart reads (#1333): one read per chart with every figure it shows.

Each read is checked against the calculation it is built on (the routes the
web app read before: `/balance/history`, `/forecast`, `/networth/history`,
`/networth`, `/spending/summary`, `/budgets/{id}/status`), so a chart and the
agent agree on every figure; the alerts against the forecast's own
`first_shortfall`. Synthetic data only; money compared as Decimal.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser.core import budgets as core_budgets
from tests.bounds import assert_like_control
from tests.conftest import today


def _make(client: TestClient, endpoint: str, body: dict[str, Any]) -> str:
    resp = client.post(endpoint, json=body)
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _row(
    client: TestClient,
    account: str,
    amount: str,
    on: date,
    *,
    category: str = "expenses.dining",
    status: str = "posted",
) -> None:
    resp = client.post(
        "/transactions",
        json={
            "account": account,
            "category": category,
            "amount": amount,
            "date": on.isoformat(),
            "payee": "Example Payee",
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text


def _get(client: TestClient, url: str, **params: Any) -> dict[str, Any]:
    resp = client.get(url, params=params)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _chart(client: TestClient, account: str, **params: Any) -> dict[str, Any]:
    return _get(client, f"/accounts/{account}/charts/balance", **params)


def _d(value: str | None) -> Decimal | None:
    return Decimal(value) if value is not None else None


@pytest.fixture
def ledger(admin_client: TestClient) -> dict[str, str]:
    """Checking with a $2,000 minimum and four months of history, two bills
    ahead that take it under the minimum and then under zero; a card with
    a $1,000 limit and charges ahead that go over it."""
    ids = {
        "checking": _make(
            admin_client,
            "/accounts",
            {
                "name": "Checking",
                "type": "checking",
                "path": "assets.checking",
                "min_balance": "2000.00",
            },
        ),
        "card": _make(
            admin_client,
            "/accounts",
            {"name": "Card", "type": "credit_card", "path": "liabilities.card"},
        ),
    }
    _make(
        admin_client,
        "/categories",
        {"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
    )
    _make(
        admin_client,
        "/categories",
        {"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    _make(
        admin_client,
        "/categories",
        {"name": "Salary", "type": "category_income", "path": "income.salary"},
    )
    assert admin_client.patch(
        f"/accounts/{ids['card']}", json={"credit_limit": "1000.00"}
    ).is_success
    t = today()
    _row(
        admin_client,
        "assets.checking",
        "4000.00",
        t - timedelta(days=120),
        category="income.salary",
    )
    _row(admin_client, "assets.checking", "-900.00", t - timedelta(days=60))
    _row(
        admin_client,
        "assets.checking",
        "-300.00",
        t - timedelta(days=59),
        category="expenses.groceries",
    )
    _row(
        admin_client, "assets.checking", "1200.00", t - timedelta(days=30), category="income.salary"
    )
    _row(admin_client, "assets.checking", "-500.00", t - timedelta(days=2))
    # Ahead: 3500 -> 1700 (under the minimum) -> -100 (under zero) -> 2400.
    _row(admin_client, "assets.checking", "-1800.00", t + timedelta(days=5), status="expected")
    _row(admin_client, "assets.checking", "-1800.00", t + timedelta(days=9), status="expected")
    _row(
        admin_client,
        "assets.checking",
        "2500.00",
        t + timedelta(days=15),
        category="income.salary",
        status="expected",
    )
    _row(admin_client, "liabilities.card", "-400.00", t - timedelta(days=10))
    _row(admin_client, "liabilities.card", "-700.00", t + timedelta(days=4), status="expected")
    return ids


class TestBalanceChart:
    def test_points_are_the_history_then_the_forecast(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        checking = ledger["checking"]
        chart = _chart(client, checking, history="3m", forecast=30)
        history = _get(client, f"/accounts/{checking}/balance/history", range="3m")
        forecast = _get(client, "/forecast", account=checking, days=30)
        t = today()

        assert chart["history"] == "3m" and chart["forecast"] == 30
        assert chart["owed"] is False and chart["today"] == t.isoformat()
        past = [p for p in chart["points"] if not p["forecast"]]
        ahead = [p for p in chart["points"] if p["forecast"]]
        # History before today, then today at the forecast's opening balance.
        assert [(p["date"], _d(p["value"])) for p in past[:-1]] == [
            (p["date"], _d(p["balance"])) for p in history["points"] if p["date"] < t.isoformat()
        ]
        assert past[-1]["date"] == t.isoformat()
        assert _d(past[-1]["value"]) == _d(forecast["start_balance"])
        assert [(p["date"], _d(p["value"])) for p in ahead] == [
            (d["date"], _d(d["balance"])) for d in forecast["days"]
        ]
        (today_marker,) = [m for m in chart["markers"] if m["kind"] == "today"]
        assert today_marker["index"] == len(past) - 1
        # Each forecast day says how many scheduled transactions land on it.
        scheduled = {m["date"]: m["count"] for m in chart["markers"] if m["kind"] == "scheduled"}
        assert scheduled == {d["date"]: len(d["events"]) for d in forecast["days"] if d["events"]}
        assert all(p["scheduled"] == len(p["events"]) for p in ahead)

    def test_lowest_alerts_and_tiles_come_from_the_server(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        checking = ledger["checking"]
        chart = _chart(client, checking, history="3m", forecast=30)
        history = _get(client, f"/accounts/{checking}/balance/history", range="3m")
        forecast = _get(client, "/forecast", account=checking, days=30)
        t = today()

        values = [_d(p["value"]) for p in chart["points"]]
        low = min(values)  # type: ignore[type-var]
        (lowest,) = [m for m in chart["markers"] if m["kind"] == "lowest"]
        assert _d(lowest["value"]) == low == Decimal("-100.00")
        assert lowest["index"] == values.index(low)
        assert lowest["date"] == (t + timedelta(days=9)).isoformat() and lowest["forecast"]
        tile = chart["tiles"]["lowest"]
        assert (tile["date"], _d(tile["value"])) == (lowest["date"], low)
        assert _d(tile["below_minimum"]) == Decimal("2100.00")
        assert tile["over_limit"] is None

        alerts = {a["kind"]: a for a in chart["alerts"]}
        assert not any(a["opening"] for a in chart["alerts"])
        assert forecast["opening_shortfall"] is False
        assert alerts["below_minimum"]["date"] == forecast["first_shortfall"]
        assert alerts["below_minimum"]["date"] == (t + timedelta(days=5)).isoformat()
        assert _d(alerts["below_minimum"]["value"]) == Decimal("1700.00")
        assert _d(alerts["below_minimum"]["threshold"]) == Decimal("2000.00")
        assert alerts["below_zero"]["date"] == (t + timedelta(days=9)).isoformat()
        assert "over_limit" not in alerts
        (minimum,) = [m for m in chart["markers"] if m["kind"] == "minimum_balance"]
        assert _d(minimum["value"]) == Decimal("2000.00")

        tiles = chart["tiles"]
        assert _d(tiles["change"]) == _d(history["change"])
        assert _d(tiles["change_pct"]) == _d(history["change_pct"])
        assert _d(tiles["current"]) == _d(history["current"])
        assert tiles["opening"]["date"] == history["points"][0]["date"]
        last = forecast["days"][-1]
        assert tiles["at_end"]["date"] == last["date"]
        assert _d(tiles["at_end"]["value"]) == _d(last["balance"]) == Decimal("2400.00")

        foot = chart["footnote"]
        assert foot["scheduled_count"] == forecast["coverage"]["schedules_active"]
        assert foot["flat"] is False

    def test_coming_up_and_the_balance_card_agree(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """Coming up reads the forecast alone (history=off): its lowest is
        today's balance or a forecast day, and its alerts are the Balance
        card's, which reads the same calculation with history before it."""
        checking = ledger["checking"]
        card = _chart(client, checking, history="3m", forecast=30)
        coming_up = _chart(client, checking, history="off", forecast=30)
        forecast = _get(client, "/forecast", account=checking, days=30)

        assert coming_up["alerts"] == card["alerts"]
        assert coming_up["tiles"]["lowest"] == card["tiles"]["lowest"]
        values = [_d(forecast["start_balance"])] + [_d(d["balance"]) for d in forecast["days"]]
        assert _d(coming_up["tiles"]["lowest"]["value"]) == min(values)  # type: ignore[type-var]
        assert coming_up["history"] is None and coming_up["tiles"]["change"] is None

    def test_a_card_charts_what_is_owed(self, ledger: dict[str, str], client: TestClient) -> None:
        card = ledger["card"]
        chart = _chart(client, card, history="1m", forecast=30)
        forecast = _get(client, "/forecast", account=card, days=30)
        t = today()

        assert chart["owed"] is True
        ahead = [p for p in chart["points"] if p["forecast"]]
        assert [_d(p["value"]) for p in ahead] == [-_d(d["balance"]) for d in forecast["days"]]  # type: ignore[operator]
        (most,) = [m for m in chart["markers"] if m["kind"] == "most_owed"]
        assert _d(most["value"]) == Decimal("1100.00")
        assert not any(m["kind"] == "lowest" for m in chart["markers"])
        assert {a["kind"] for a in chart["alerts"]} == {"over_limit"}
        (over,) = chart["alerts"]
        assert over["date"] == (t + timedelta(days=4)).isoformat()
        assert _d(over["value"]) == Decimal("1100.00") and over["threshold"] is None
        assert _d(chart["tiles"]["lowest"]["over_limit"]) == Decimal("100.00")
        history = _get(client, f"/accounts/{card}/balance/history", range="1m")
        assert _d(chart["tiles"]["change"]) == -_d(history["change"])  # type: ignore[operator]
        # The limit is its own field, withheld with amounts as on the account.
        assert _d(chart["credit_limit"]) == Decimal("1000.00") and over["threshold"] is None
        assert not any(m["kind"] == "credit_limit" for m in chart["markers"])
        withheld = _chart(client, card, history="1m", forecast=30, withhold="amount")
        assert "credit_limit" not in withheld
        assert "over_limit" not in withheld["tiles"]["lowest"]
        # The over-limit alert belongs to the withheld limit.
        assert not any(a["kind"] == "over_limit" for a in withheld["alerts"])

    def test_a_percent_from_1000_is_left_out(self, admin_client: TestClient) -> None:
        account = _make(
            admin_client,
            "/accounts",
            {"name": "Savings", "type": "savings", "path": "assets.savings"},
        )
        _make(
            admin_client,
            "/categories",
            {"name": "Salary", "type": "category_income", "path": "income"},
        )
        _row(
            admin_client, "assets.savings", "1.00", today() - timedelta(days=200), category="income"
        )
        _row(
            admin_client,
            "assets.savings",
            "5000.00",
            today() - timedelta(days=20),
            category="income",
        )
        history = _get(admin_client, f"/accounts/{account}/balance/history", range="3m")
        assert Decimal(history["change_pct"]) >= 1000
        chart = _chart(admin_client, account, history="3m")
        assert chart["tiles"]["change_pct"] is None
        assert _d(chart["tiles"]["change"]) == _d(history["change"])
        assert chart["footnote"] is None and chart["alerts"] == []
        assert not any(m["kind"] == "today" for m in chart["markers"])

    def test_a_low_between_samples_is_drawn(self, admin_client: TestClient) -> None:
        """A weekly-sampled window still draws and marks its true low."""
        account = _make(
            admin_client,
            "/accounts",
            {"name": "Checking", "type": "checking", "path": "assets.checking"},
        )
        _make(
            admin_client,
            "/categories",
            {"name": "Misc", "type": "category_expense", "path": "expenses"},
        )
        t = today()
        _row(
            admin_client,
            "assets.checking",
            "1000.00",
            t - timedelta(days=1500),
            category="expenses",
        )
        history = _get(admin_client, f"/accounts/{account}/balance/history", range="5y")
        sampled = {p["date"] for p in history["points"]}
        dip = next(
            t - timedelta(days=n)
            for n in range(300, 400)
            if (t - timedelta(days=n)).isoformat() not in sampled
        )
        _row(admin_client, "assets.checking", "-800.00", dip, category="expenses")
        _row(
            admin_client, "assets.checking", "800.00", dip + timedelta(days=1), category="expenses"
        )
        for forecast in (None, 30):
            params = {"forecast": forecast} if forecast else {}
            chart = _chart(admin_client, account, history="5y", **params)
            (lowest,) = [m for m in chart["markers"] if m["kind"] == "lowest"]
            assert lowest["date"] == dip.isoformat() and _d(lowest["value"]) == Decimal("200.00")
            assert chart["points"][lowest["index"]]["date"] == dip.isoformat()

        # A low after the last sample before today: with the forecast on,
        # today's point is the forecast's, and the low still joins the line.
        recent = next(
            t - timedelta(days=n)
            for n in range(6, 1, -1)
            if (t - timedelta(days=n)).isoformat() not in sampled
            and (t - timedelta(days=n)).isoformat() > max(d for d in sampled if d < t.isoformat())
        )
        _row(admin_client, "assets.checking", "-950.00", recent, category="expenses")
        _row(
            admin_client,
            "assets.checking",
            "950.00",
            recent + timedelta(days=1),
            category="expenses",
        )
        for forecast in (None, 30):
            params = {"forecast": forecast} if forecast else {}
            chart = _chart(admin_client, account, history="5y", **params)
            (lowest,) = [m for m in chart["markers"] if m["kind"] == "lowest"]
            assert (lowest["date"], _d(lowest["value"])) == (recent.isoformat(), Decimal("50.00"))
            assert chart["points"][lowest["index"]]["date"] == recent.isoformat()
            assert chart["tiles"]["lowest"]["date"] == recent.isoformat()

    # The ledger day reads the household time zone from the database.
    @pytest.mark.usefixtures("migrated_engine")
    def test_an_account_under_zero_today_says_so_today(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Today's opening balance is the alerts' first point: overdrawn now,
        with a deposit due today that lifts day 0 back above zero."""
        from types import SimpleNamespace

        from purser import charts, networth, schedules
        from purser.core import forecasting as core_forecasting

        t = today()
        forecast = core_forecasting.forecast_balance(
            start_balance=Decimal("-50.00"),
            start=t,
            horizon_days=30,
            items=[
                core_forecasting.ExpectedItem(date=t, amount=Decimal("500.00"), label="Pay"),
                core_forecasting.ExpectedItem(
                    date=t + timedelta(days=5), amount=Decimal("-100.00"), label="Power"
                ),
            ],
        )
        assert forecast.first_shortfall is None  # day 0 already holds the deposit
        # What the agent reads (/forecast, the MCP forecast tool) says so too.
        assert forecast.opening_shortfall is True
        monkeypatch.setattr(
            schedules,
            "forecast_account",
            lambda session, *, account_ref, horizon_days, today: {
                "forecast": forecast,
                "coverage": {"schedules_active": 1, "suggestions_open": 0},
                "schedules_ending": [],
            },
        )
        monkeypatch.setattr(networth, "account_first_activity", lambda session, account: None)
        account = SimpleNamespace(
            id="a-1",
            type="checking",
            closed_at=None,
            min_balance=None,
            credit_limit=None,
            currency="USD",
        )
        chart = charts.balance_chart(None, account, history=None, forecast_days=30)  # type: ignore[arg-type]
        (alert,) = chart["alerts"]
        assert (alert["kind"], alert["date"], alert["value"]) == (
            "below_zero",
            t,
            Decimal("-50.00"),
        )
        assert alert["opening"] is True
        assert chart["tiles"]["lowest"]["value"] == Decimal("-50.00")

    def test_refusals(self, ledger: dict[str, str], client: TestClient) -> None:
        url = f"/accounts/{ledger['checking']}/charts/balance"
        assert client.get(url, params={"history": "off"}).status_code == 422
        assert client.get(url, params={"forecast": 0}).status_code == 422
        assert client.get(url, params={"forecast": 366}).status_code == 422

    def test_each_scheduled_day_carries_its_occurrences(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """#1442, decision 379: a scheduled day's events name each
        occurrence the way Bills and Needs attention do (the instance's
        transaction id, the schedule and its rule slot) with the payee and
        the amount in the register's sign, so a client draws the day's card
        from this one read."""
        checking = ledger["checking"]
        t = today()
        made = client.post(
            "/schedules",
            json={
                "account": "assets.checking",
                "payee": "Example Utility",
                "category": "expenses.groceries",
                "rrule": "FREQ=WEEKLY",
                "dtstart": (t + timedelta(days=1)).isoformat(),
                "amount": "-60.00",
            },
        )
        assert made.status_code == 201, made.text
        sid = made.json()["id"]
        bills = {i["transaction_id"]: i for i in _get(client, f"/schedules/{sid}")["instances"]}

        chart = _chart(client, checking, history="off", forecast=90)
        days = [p for p in chart["points"] if p["forecast"]]
        # Only the days with occurrences carry any; the rest stay empty.
        scheduled = {m["date"] for m in chart["markers"] if m["kind"] == "scheduled"}
        assert {p["date"] for p in days if p["events"]} == scheduled
        mine = [(p["date"], e) for p in days for e in p["events"] if e["schedule_id"] == sid]
        instances = [(on, e) for on, e in mine if e["transaction_id"] is not None]
        projected = [(on, e) for on, e in mine if e["transaction_id"] is None]
        assert instances and projected
        for on, e in mine:
            assert e["payee"] == "Example Utility"
            assert _d(e["amount"]) == Decimal("-60.00")
            assert e["occurrence_date"] == on
        for on, e in instances:
            # Bills (the schedule's instances) lists the same occurrence.
            bill = bills[e["transaction_id"]]
            assert (bill["occurrence_date"], bill["date"]) == (e["occurrence_date"], on)
            assert not e["projected"]
        for on, e in projected:
            # A projected slot is addressed by schedule and slot, as Bills does.
            assert e["projected"] and e["certainty"]["slot"]["occurrence_date"] == on
            slot = client.get(f"/schedules/{sid}/occurrences/{on}/certainty")
            assert slot.status_code == 200, slot.text
        # A one-off expected row has no schedule: its transaction id alone,
        # as Needs attention lists it.
        unmatched = {r["transaction_id"] for r in client.get("/matching/unmatched").json()}
        (one_off,) = [e for p in days for e in p["events"] if p["date"] == days[5]["date"]]
        assert one_off["schedule_id"] is None and one_off["occurrence_date"] is None
        assert one_off["payee"] == "Example Payee" and one_off["transaction_id"] in unmatched

        # The same events as /forecast sends them, so the agent agrees.
        forecast = _get(client, "/forecast", account=checking, days=90)
        assert [d["events"] for d in forecast["days"]] == [p["events"] for p in days]

        # Withholding payees drops them from the card, as every read does.
        hidden = client.get(
            f"/accounts/{checking}/charts/balance",
            params={"history": "off", "forecast": 90, "withhold": "payee"},
        )
        assert hidden.status_code == 200 and "Example Utility" not in hidden.text


class TestSchedulesEnding:
    """#1903: the forecast names the schedules that end inside the period."""

    def _schedule(self, client: TestClient, name: str, **over: Any) -> str:
        body = {
            "account": "assets.checking",
            "payee": name,
            "category": "expenses.groceries",
            "rrule": "FREQ=WEEKLY",
            "dtstart": (today() + timedelta(days=1)).isoformat(),
            "amount": "-10.00",
            **over,
        }
        return _make(client, "/schedules", body)

    def _ending(self, client: TestClient, account: str, days: int) -> list[tuple[str, str]]:
        chart = _chart(client, account, history="3m", forecast=days)
        found = chart["schedules_ending"]
        # /forecast sends the same list, and each date is a marked day.
        assert _get(client, "/forecast", account=account, days=days)["schedules_ending"] == found
        marked = {m["date"] for m in chart["markers"] if m["kind"] == "scheduled"}
        assert {e["last_date"] for e in found} <= marked
        return [(e["name"], e["last_date"]) for e in found]

    def test_names_the_schedules_whose_last_occurrence_is_in_the_period(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        checking, t = ledger["checking"], today()
        day = lambda n: (t + timedelta(days=n)).isoformat()  # noqa: E731
        # Weekly from day 1; the end date falls between two occurrences.
        ends = self._schedule(client, "Example Payroll", amount="900.00", ends_on=day(19))
        self._schedule(client, "Example Gym", rrule="FREQ=WEEKLY;COUNT=2")
        # Named by its memo when it has no payee, as the day's card does.
        self._schedule(client, "", payee=None, memo="Example plan", rrule="FREQ=DAILY;COUNT=3")
        self._schedule(client, "Example Later", ends_on=day(60))
        self._schedule(client, "Example Always")
        # One occurrence is not a schedule that ends.
        self._schedule(client, "Example Once", rrule=None, once=True)

        chart = _chart(client, checking, history="3m", forecast=30)
        assert chart["schedules_ending"][2]["schedule_id"] == ends
        found = self._ending(client, checking, 30)
        assert found == [
            ("Example plan", day(3)),
            ("Example Gym", day(8)),
            ("Example Payroll", day(15)),
        ]
        # A longer look ahead reaches the other's end; a shorter one, fewer.
        assert ("Example Later", day(57)) in self._ending(client, checking, 90)
        assert self._ending(client, checking, 7) == [("Example plan", day(3))]
        # Nothing without a forecast, on another account, or once paused.
        assert _chart(client, checking, history="3m")["schedules_ending"] == []
        assert self._ending(client, ledger["card"], 30) == []
        assert client.post(f"/schedules/{ends}/pause").is_success
        assert "Example Payroll" not in dict(self._ending(client, checking, 30))

    def test_schedules_that_share_a_name_are_one_entry(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        day = lambda n: (today() + timedelta(days=n)).isoformat()  # noqa: E731
        ids = [
            self._schedule(client, "Example Corp", amount=amount, rrule=f"FREQ=WEEKLY;COUNT={n}")
            for amount, n in (("900.00", 2), ("50.00", 4), ("20.00", 3))
        ]
        self._schedule(client, "Example Corp", ends_on=day(60))  # ends later: not counted
        self._schedule(client, "Example Gym", rrule="FREQ=WEEKLY;COUNT=3")
        # One entry on the last day of them all, in its place by that day.
        assert self._ending(client, ledger["checking"], 30) == [
            ("Example Gym", day(15)),
            ("Example Corp (3 schedules)", day(22)),
        ]
        chart = _chart(client, ledger["checking"], history="3m", forecast=30)
        assert chart["schedules_ending"][1]["schedule_id"] == ids[1]
        assert self._ending(client, ledger["checking"], 10) == [("Example Corp", day(8))]

    def test_follows_a_skipped_and_a_moved_last_occurrence(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        checking, t = ledger["checking"], today()
        sid = self._schedule(client, "Example Gym", rrule="FREQ=WEEKLY;COUNT=3")
        rows = {
            i["occurrence_date"]: i["transaction_id"]
            for i in _get(client, f"/schedules/{sid}")["instances"]
        }
        last = rows[(t + timedelta(days=15)).isoformat()]
        moved = client.patch(
            f"/transactions/{last}", json={"date": (t + timedelta(days=17)).isoformat()}
        )
        assert moved.is_success, moved.text
        when = (t + timedelta(days=17)).isoformat()
        assert self._ending(client, checking, 30) == [("Example Gym", when)]
        # Moved past the period, the schedule still has an occurrence to come.
        assert self._ending(client, checking, 16) == []
        # Skipped, the one before it is the last.
        skipped = client.post(f"/expected/{last}/skip", json={})
        assert skipped.is_success, skipped.text
        assert self._ending(client, checking, 30) == [
            ("Example Gym", (t + timedelta(days=8)).isoformat())
        ]
        # The same when the period stops before the skipped one.
        assert self._ending(client, checking, 10) == [
            ("Example Gym", (t + timedelta(days=8)).isoformat())
        ]
        # What is left is late: no occurrence of the period is its last.
        for days in (1, 8):
            row = rows[(t + timedelta(days=days)).isoformat()]
            late = {"date": (t - timedelta(days=9 - days)).isoformat()}
            assert client.patch(f"/transactions/{row}", json=late).is_success
        assert self._ending(client, checking, 30) == []

    def test_follows_a_schedule_whose_timing_varies(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        checking, t = ledger["checking"], today()
        self._schedule(client, "Example Produce", rrule="FREQ=WEEKLY;COUNT=5", timing_varies=True)
        assert self._ending(client, checking, 28) == []
        assert self._ending(client, checking, 30) == [
            ("Example Produce", (t + timedelta(days=29)).isoformat())
        ]

    def test_an_occurrence_without_an_amount_still_counts(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """A card payment with No estimate plans no amount after the next one,
        and the schedule goes on all the same."""
        assert client.patch(
            f"/accounts/{ledger['card']}", json={"statement_close_day": 5}
        ).is_success
        t = today()
        _make(
            client,
            "/schedules",
            {
                "account": "assets.checking",
                "counterparty_account": "liabilities.card",
                "memo": "Card payment",
                "rrule": "FREQ=WEEKLY;COUNT=12",
                "dtstart": (t + timedelta(days=2)).isoformat(),
                "amount_type": "estimated",
                "payment_amount": "cycle_to_date",
                "later_estimate": "none",
            },
        )
        chart = _chart(client, ledger["checking"], history="off", forecast=90)
        landed = [p["date"] for p in chart["points"] for e in p["events"] or [] if e["schedule_id"]]
        (row,) = chart["schedules_ending"]
        assert landed and max(landed) < row["last_date"]
        assert row["last_date"] == (t + timedelta(days=2 + 11 * 7)).isoformat()

    def test_a_withheld_payee_is_withheld_here_too(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        self._schedule(client, "Example Gym", rrule="FREQ=WEEKLY;COUNT=2")
        for url in (
            f"/accounts/{ledger['checking']}/charts/balance?forecast=30",
            "/forecast?account=assets.checking&days=30",
        ):
            for field in ("payee", "description"):
                hidden = client.get(f"{url}&withhold={field}")
                assert hidden.status_code == 200, hidden.text
                (row,) = hidden.json()["schedules_ending"]
                assert row["last_date"] and row.get("name") != "Example Gym", field


class TestNetWorthChart:
    def test_matches_net_worth_and_its_history(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        chart = _get(client, "/charts/net-worth")
        history = _get(client, "/networth/history")
        now = _get(client, "/networth")
        assert chart["range"] == history["range"] and chart["ranges"] == history["ranges"]
        assert [(p["date"], _d(p["value"])) for p in chart["points"]] == [
            (p["date"], _d(p["net_worth"])) for p in history["points"]
        ]
        tiles = chart["tiles"]
        assert _d(tiles["net_worth"]) == _d(now["net_worth"])
        assert _d(tiles["assets"]) == _d(now["assets"])
        assert _d(tiles["liabilities"]) == -_d(now["liabilities"])  # type: ignore[operator]
        assert _d(tiles["assets"]) + _d(tiles["liabilities"]) == _d(tiles["net_worth"])  # type: ignore[operator]
        assert _d(tiles["change"]) == _d(history["change"])
        pct = history["change_pct"]
        expected = None if pct is None or abs(Decimal(pct)) >= 1000 else Decimal(pct)
        assert _d(tiles["change_pct"]) == expected


class TestSpendingChart:
    def test_bars_shares_rest_and_changes(self, ledger: dict[str, str], client: TestClient) -> None:
        t = today()
        start, end = t - timedelta(days=89), t
        prev_start, prev_end = t - timedelta(days=179), t - timedelta(days=90)
        chart = _get(
            client,
            "/charts/spending",
            start=start.isoformat(),
            end=end.isoformat(),
            limit=1,
            previous_start=prev_start.isoformat(),
            previous_end=prev_end.isoformat(),
        )
        summary = _get(
            client,
            "/spending/summary",
            group_by="category",
            rollup="true",
            start=start.isoformat(),
            end=end.isoformat(),
            limit=1,
        )
        income = _get(
            client,
            "/spending/summary",
            category="income",
            start=start.isoformat(),
            end=end.isoformat(),
            limit=1,
        )
        total = Decimal(summary["grand_total"])
        assert _d(chart["total"]) == total == Decimal("2100.00")
        (bar,) = chart["bars"]
        (group,) = summary["groups"]
        assert (bar["key"], bar["name"], _d(bar["total"])) == (
            group["key"],
            group["name"],
            _d(group["total"]),
        )
        assert bar["key"] == "expenses.dining" and bar["share_pct"] == 86  # 1800 / 2100
        rest = chart["everything_else"]
        assert _d(rest["total"]) == Decimal("300.00") and rest["share_pct"] == 14
        # Nothing was spent in the period before: each change is the total.
        assert _d(bar["previous"]) == 0 and _d(bar["change"]) == _d(bar["total"])
        tiles = chart["tiles"]
        assert _d(tiles["income"]) == -Decimal(income["grand_total"]) == Decimal("1200.00")
        assert _d(tiles["left_over"]) == Decimal("-900.00")
        assert tiles["left_over_pct"] is None
        previous = tiles["previous"]
        assert _d(previous["income"]) == Decimal("4000.00")
        assert _d(previous["left_over_change"]) == Decimal("-4900.00")

    def test_refusals(self, ledger: dict[str, str], client: TestClient) -> None:
        t = today().isoformat()
        assert (
            client.get("/charts/spending", params={"start": t, "end": "2000-01-01"}).status_code
            == 422
        )
        resp = client.get("/charts/spending", params={"start": t, "end": t, "previous_start": t})
        assert resp.status_code == 422


class TestBudgetChart:
    def test_bars_are_the_status_top_most_lines(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        start = core_budgets.add_months(core_budgets.month_start(today()), -2)
        created = client.post(
            "/budgets",
            json={
                "name": "Household",
                "starts_on": start.isoformat(),
                "lines": [
                    {
                        "category": "expenses.dining",
                        "amount": "100.00",
                        "effective_from": start.isoformat(),
                    },
                    {
                        "category": "income.salary",
                        "amount": "1000.00",
                        "effective_from": start.isoformat(),
                    },
                    {"category": "expenses.groceries", "period": "yearly", "amount": "2400.00"},
                ],
            },
        )
        assert created.status_code == 201, created.text
        budget = created.json()["id"]
        chart = _get(client, f"/budgets/{budget}/charts/actual")
        status = _get(client, f"/budgets/{budget}/status")
        kinds = {g["kind"]: g for g in chart["groups"]}
        monthly = [line for line in status["lines"] if line["top_most"]]
        assert [b["category"] for b in kinds["expense"]["bars"]] == [
            line["category"] for line in monthly if line["kind"] == "expense"
        ]
        for bar in [b for g in chart["groups"] for b in g["bars"]]:
            line = next(
                line
                for line in status["lines"] + status["yearly_lines"]
                if line["category"] == bar["category"]
            )
            for key in ("budget", "actual", "variance", "scheduled_remaining", "expected_to_date"):
                assert _d(bar[key]) == _d(line[key]), key
            assert bar["state"] == line["state"]
        assert kinds["expense"]["bars"][0]["name"] == "Dining"
        assert chart["counts"]["bars"] == sum(len(g["bars"]) for g in chart["groups"])
        assert chart["counts"]["over"] == sum(
            1
            for g in chart["groups"]
            for b in g["bars"]
            if b["kind"] == "expense" and b["state"] == "over"
        )
        assert chart["legend"]["paced"] == status["paced"]
        withheld = _get(client, f"/budgets/{budget}/charts/actual", withhold="amount")
        bar = withheld["groups"][0]["bars"][0]
        assert "budget" not in bar and "variance" not in bar and "actual" in bar

    @staticmethod
    def _bar_names(
        client: TestClient, categories: dict[str, str], lines: list[str]
    ) -> list[list[str]]:
        """The names a budget's bars show, level by level, for these
        categories (path: name) and a line on each of ``lines``."""
        for path, name in categories.items():
            kind = "category_income" if path.startswith("income.") else "category_expense"
            _make(client, "/categories", {"name": name, "type": kind, "path": path})
        created = client.post(
            "/budgets",
            json={
                "name": "Household",
                "starts_on": core_budgets.month_start(today()).isoformat(),
                "lines": [{"category": path, "amount": "120.00"} for path in lines],
            },
        )
        assert created.status_code == 201, created.text
        chart = _get(client, f"/budgets/{created.json()['id']}/charts/actual")
        names = {b["category"]: b["name"] for g in chart["groups"] for b in g["bars"]}
        return [names[path].split(" \u203a ") for path in lines]

    def test_bars_with_the_same_name_read_with_their_parent(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """Two lines whose categories share a name (#1703) are told apart by
        their parents' names; a name no other bar has stays as it is."""
        assert self._bar_names(
            client,
            {
                "expenses.auto": "Auto",
                "expenses.auto.insurance": "Insurance",
                "expenses.home": "Home",
                "expenses.home.insurance": "Insurance",
            },
            ["expenses.auto.insurance", "expenses.home.insurance", "expenses.dining"],
        ) == [["Auto", "Insurance"], ["Home", "Insurance"], ["Dining"]]

    def test_bars_carry_as_many_parents_as_tell_them_apart(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """Where the parents share a name too, the next one up is added, and
        only to the bars that need it."""
        assert self._bar_names(
            client,
            {
                "expenses.auto": "Auto",
                "expenses.auto.insurance": "Insurance",
                "expenses.auto.insurance.car": "Car",
                "expenses.home": "Home",
                "expenses.home.insurance": "Insurance",
                "expenses.home.insurance.car": "Car",
                "expenses.home.rental": "Rental",
                "expenses.home.rental.car": "Car",
            },
            [
                "expenses.auto.insurance.car",
                "expenses.home.insurance.car",
                "expenses.home.rental.car",
            ],
        ) == [["Auto", "Insurance", "Car"], ["Home", "Insurance", "Car"], ["Rental", "Car"]]

    def test_a_spending_and_an_income_bar_with_one_name_read_with_their_root(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        names = self._bar_names(
            client,
            {"expenses.consulting": "Consulting", "income.consulting": "Consulting"},
            ["expenses.consulting", "income.consulting"],
        )
        assert names == [["Expenses", "Consulting"], ["Income", "Consulting"]]

    def test_a_parent_with_no_category_of_its_own_reads_as_words(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """A parent path no category carries is named from its label."""
        names = self._bar_names(
            client,
            {
                "expenses.second_home.insurance": "Insurance",
                "expenses.auto": "Auto",
                "expenses.auto.insurance": "Insurance",
            },
            ["expenses.second_home.insurance", "expenses.auto.insurance"],
        )
        assert names == [["Second home", "Insurance"], ["Auto", "Insurance"]]

    def test_bars_no_parent_tells_apart_keep_their_name(
        self, ledger: dict[str, str], client: TestClient
    ) -> None:
        """Two categories of one name under one parent: more parents would
        only lengthen both."""
        names = self._bar_names(
            client,
            {"expenses.pets_1": "Pets", "expenses.pets_2": "Pets"},
            ["expenses.pets_1", "expenses.pets_2"],
        )
        assert names == [["Pets"], ["Pets"]]


def _qif_years(years: int) -> str:
    """A bank account's QIF with a salary and two categorized payments every
    week for `years` years: the history a Quicken user brings."""
    lines = ["!Account", "NChecking", "TBank", "^", "!Type:Bank"]
    day = today() - timedelta(days=365 * years)
    n = 0
    while day < today():
        for amount, category in (
            ("1500.00", "Salary"),
            ("-640.25", "Groceries"),
            ("-212.10", "Dining"),
        ):
            n += 1
            lines += [f"D{day:%m/%d/%Y}", f"T{amount}", f"PPayee {n % 40}", f"L{category}", "^"]
        day += timedelta(days=7)
    return "\n".join(lines) + "\n"


# A chart read replaces the reads its chart made before: it may cost at most
# about what they cost together (best of five, load-proof; tests/bounds.py).
AT_MOST = 2.0


@pytest.fixture
def ten_years(admin_client: TestClient) -> str:
    """Checking with ten years of weekly categorized history, imported from
    QIF; the account's id."""
    account = _make(
        admin_client,
        "/accounts",
        {"name": "Checking", "type": "checking", "path": "assets.checking"},
    )
    for name, type_, path in (
        ("Groceries", "category_expense", "expenses.groceries"),
        ("Dining", "category_expense", "expenses.dining"),
        ("Salary", "category_income", "income.salary"),
    ):
        _make(admin_client, "/categories", {"name": name, "type": type_, "path": path})
    imported = admin_client.post(
        "/import/qif",
        json={
            "content": _qif_years(10),
            "account_map": {"Checking": account},
            "category_map": {
                "Groceries": "expenses.groceries",
                "Dining": "expenses.dining",
                "Salary": "income.salary",
            },
        },
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["imported"] > 1500
    return account


def test_balance_and_net_worth_reads_at_user_scale(
    admin_client: TestClient, ten_years: str
) -> None:
    """Ten years of weekly history: each read stays bounded in points and
    costs about what the reads it replaces cost together."""
    account = ten_years
    chart = _chart(admin_client, account, history="all", forecast=365)
    assert len(chart["points"]) <= 400 + 2 + 366
    assert "all" in chart["ranges"]

    def replaced() -> None:
        _get(admin_client, f"/accounts/{account}/balance/history", range="all")
        _get(admin_client, "/forecast", account=account, days=365)

    def read() -> None:
        _chart(admin_client, account, history="all", forecast=365)

    assert_like_control(read, replaced, what="balance chart read", at_most=AT_MOST)

    def net_worth_replaced() -> None:
        _get(admin_client, "/networth/history", range="all")
        _get(admin_client, "/networth")

    assert_like_control(
        lambda: _get(admin_client, "/charts/net-worth", range="all"),
        net_worth_replaced,
        what="net worth chart read",
        at_most=AT_MOST,
    )


def test_spending_and_budget_reads_at_user_scale(admin_client: TestClient, ten_years: str) -> None:
    """The spending read with a previous period replaces four summaries; the
    budget read replaces the status the chart was drawn from."""
    t = today()
    window = {"start": (t - timedelta(days=364)).isoformat(), "end": t.isoformat()}
    before = {
        "start": (t - timedelta(days=729)).isoformat(),
        "end": (t - timedelta(days=365)).isoformat(),
    }
    chart = _get(
        admin_client,
        "/charts/spending",
        **window,
        limit=200,
        previous_start=before["start"],
        previous_end=before["end"],
    )
    assert {b["key"] for b in chart["bars"]} == {"expenses.groceries", "expenses.dining"}
    assert Decimal(chart["tiles"]["income"]) > 0 and chart["tiles"]["previous"] is not None

    def spending_replaced() -> None:
        for span in (window, before):
            _get(
                admin_client,
                "/spending/summary",
                group_by="category",
                rollup="true",
                limit=200,
                **span,
            )
            _get(admin_client, "/spending/summary", category="income", limit=1, **span)

    assert_like_control(
        lambda: _get(
            admin_client,
            "/charts/spending",
            **window,
            limit=200,
            previous_start=before["start"],
            previous_end=before["end"],
        ),
        spending_replaced,
        what="spending chart read",
        at_most=AT_MOST,
    )

    start = core_budgets.add_months(core_budgets.month_start(t), -24)
    created = admin_client.post(
        "/budgets",
        json={
            "name": "Household",
            "starts_on": start.isoformat(),
            "lines": [
                {
                    "category": "expenses.groceries",
                    "amount": "2600.00",
                    "effective_from": start.isoformat(),
                },
                {
                    "category": "expenses.dining",
                    "amount": "800.00",
                    "effective_from": start.isoformat(),
                },
                {
                    "category": "income.salary",
                    "amount": "6000.00",
                    "effective_from": start.isoformat(),
                },
            ],
        },
    )
    assert created.status_code == 201, created.text
    budget = created.json()["id"]
    assert _get(admin_client, f"/budgets/{budget}/charts/actual")["counts"]["bars"] == 3
    for period in (None, str(t.year)):
        params = {"period": period} if period else {}
        assert_like_control(
            lambda p=params: _get(admin_client, f"/budgets/{budget}/charts/actual", **p),
            lambda p=params: _get(admin_client, f"/budgets/{budget}/status", **p),
            what=f"budget chart read ({period or 'month'})",
            at_most=AT_MOST,
        )
