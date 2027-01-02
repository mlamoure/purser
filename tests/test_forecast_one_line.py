# ruff: noqa: F401, F811  (pytest fixtures re-exported from sibling modules)
"""The forecast is one line (#1901): an estimated amount counts at its own
figure and carries no range. The answers a released app reads still have the
range's fields, empty (decision 312).
"""

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from purser import crypto
from purser.core import forecasting as core_forecasting
from tests.conftest import today
from tests.test_mcp import (
    LiveServer,
    live_server,
    seeded_tokens,
)
from tests.test_mcp_apps import _mcp_call_raw, _read_resource
from tests.test_schedules import (
    _card_purchase,
    _near_term_bymonthday,
    seeded,
    with_card,
)

D = Decimal


_AMOUNTS = st.decimals(min_value=D("-5000"), max_value=D("5000"), places=2, allow_nan=False)
# Day offset: negative is overdue and lands on day 0, past the end is ignored.
_ITEMS = st.lists(st.tuples(st.integers(-3, 40), _AMOUNTS), max_size=12)


@given(items=_ITEMS, start_balance=_AMOUNTS)
def test_every_day_is_the_opening_balance_and_what_has_landed(
    items: list[tuple[int, Decimal]], start_balance: Decimal
) -> None:
    start, horizon = date(2026, 10, 1), 30
    forecast = core_forecasting.forecast_balance(
        start_balance=start_balance,
        start=start,
        horizon_days=horizon,
        items=[
            core_forecasting.ExpectedItem(
                date=start + timedelta(days=offset), amount=amount, label="Bill"
            )
            for offset, amount in items
        ],
    )
    assert len(forecast.days) == horizon + 1
    for n, day in enumerate(forecast.days):
        assert day.balance == start_balance + sum((a for o, a in items if o <= n), D(0))


# --------------------------------------------------------------------------
# REST: the range is gone, its fields stay empty
# --------------------------------------------------------------------------


def _settle_history(
    engine: Engine,
    schedule_id: str,
    history: list[tuple[str, date]],
    *,
    account_path: str = "assets.checking",
    category_path: str = "expenses.housing",
) -> None:
    """Past occurrences of a schedule, each settled by a posted bank row
    through a confirmed match — the history ``matched_actuals`` reads."""
    with engine.begin() as conn:
        account = conn.execute(
            text("SELECT id FROM accounts WHERE path = :p"), {"p": account_path}
        ).scalar_one()
        category = conn.execute(
            text("SELECT id FROM accounts WHERE path = :p"), {"p": category_path}
        ).scalar_one()
        for amount, on in history:
            posted = conn.execute(
                text(
                    "INSERT INTO transactions (date, description_enc, status, origin)"
                    " VALUES (:d, :desc, 'posted', 'import') RETURNING id"
                ),
                {"d": on, "desc": crypto.encrypt("SYNTHETIC BILL")},
            ).scalar_one()
            expected = conn.execute(
                text(
                    "INSERT INTO transactions (date, status, origin, schedule_id, superseded_by)"
                    " VALUES (:d, 'void', 'rule', :s, :p) RETURNING id"
                ),
                {"d": on, "s": schedule_id, "p": posted},
            ).scalar_one()
            for tx in (posted, expected):
                conn.execute(
                    text(
                        "INSERT INTO postings (transaction_id, account_id, amount)"
                        " VALUES (:tx, :a, :amt), (:tx, :c, :neg)"
                    ),
                    {"tx": tx, "a": account, "c": category, "amt": D(amount), "neg": -D(amount)},
                )
            conn.execute(
                text(
                    "INSERT INTO matches (expected_id, posted_id, score, variance, state)"
                    " VALUES (:e, :p, 0.9, 0, 'confirmed')"
                ),
                {"e": expected, "p": posted},
            )


def _past(weeks: int) -> date:
    return today() - timedelta(weeks=weeks)


def _events(client: TestClient, account: str, days: int) -> tuple[dict[str, Any], list[Any]]:
    resp = client.get("/forecast", params={"account": account, "days": days})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body, [e for d in body["days"] for e in d["events"]]


def _utilities(client: TestClient, engine: Engine) -> str:
    """An average of three amounts that differ: 106.67 a week."""
    sid = client.post(
        "/schedules",
        json={
            "name": "Utilities",
            "account": "assets.checking",
            "category": "expenses.housing",
            "rrule": "FREQ=WEEKLY",
            "amount_type": "estimated",
            "amount": "-100.00",
            "estimate_basis": "rolling_avg_3",
        },
    ).json()["id"]
    _settle_history(
        engine, sid, [("-100.00", _past(1)), ("-130.00", _past(2)), ("-90.00", _past(3))]
    )
    client.post("/schedules/materialize")  # instances follow the estimate
    return str(sid)


class TestRest:
    def test_an_estimate_counts_at_its_amount_and_has_no_range(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _utilities(client, migrated_engine)
        body, events = _events(client, "assets.checking", 90)
        mine = [e for e in events if e["label"] == "Utilities"]
        assert any(e["projected"] for e in mine) and any(e["transaction_id"] for e in mine)
        for event in mine:
            assert (event["amount"], event["basis"]) == ("-106.6667", "rolling_avg_3")
        # Purser 2027.1.0 for Linux and Mac reads these fields.
        assert all("range" in e and e["range"] is None for e in events)
        for day in body["days"]:
            assert {"low", "high"} <= day.keys()
            assert day["low"] is None and day["high"] is None
        assert {"pessimistic_low", "optimistic_low"} <= body.keys()
        assert body["pessimistic_low"] is None and body["optimistic_low"] is None

    def test_the_chart_has_no_band_and_no_worst_case(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _utilities(client, migrated_engine)
        checking = next(
            a["id"] for a in client.get("/accounts").json() if a["path"] == "assets.checking"
        )
        url = f"/accounts/{checking}/charts/balance"
        chart = client.get(url, params={"history": "off", "forecast": 30}).json()
        assert chart["footnote"]["banded"] is False
        assert "could_dip" in chart["footnote"] and chart["footnote"]["could_dip"] is None
        ahead = [p for p in chart["points"] if p["forecast"]]
        assert any(p["events"] for p in ahead)
        assert all({"low", "high"} <= p.keys() for p in ahead)
        assert all(p["low"] is None and p["high"] is None for p in ahead)
        assert all(e["range"] is None for p in ahead for e in p["events"])

    def test_the_shortfall_alert_reads_the_line(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import schedules as service
        from purser.db import get_sessionmaker

        client.post(
            "/categories",
            json={"name": "Salary", "type": "category_income", "path": "income.salary"},
        )
        sid = client.post(
            "/schedules",
            json={
                "name": "Big bill",
                "account": "assets.checking",
                "category": "expenses.housing",
                # One occurrence in 2 days, the next a quarter later: the
                # nightly scan's 30 days see exactly one.
                "rrule": "FREQ=MONTHLY;INTERVAL=3",
                "dtstart": (today() + timedelta(days=2)).isoformat(),
                "amount_type": "estimated",
                "amount": "-1000.00",
                "estimate_basis": "rolling_avg_3",
            },
        ).json()["id"]
        _settle_history(migrated_engine, sid, [("-900.00", _past(4)), ("-1500.00", _past(8))])
        client.post("/schedules/materialize")  # the point: -1200
        # Opening 1300 after the history rows: the low is 100.
        client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "income.salary",
                "amount": "3700.00",
                "date": _past(9).isoformat(),
                "status": "posted",
            },
        )
        with migrated_engine.begin() as conn:
            conn.execute(text("UPDATE accounts SET min_balance = 0 WHERE path = 'assets.checking'"))
        body, _ = _events(client, "assets.checking", 20)
        assert min(D(d["balance"]) for d in body["days"]) == D("100")
        assert body["first_shortfall"] is None
        service.shortfall_scan_job()
        with get_sessionmaker()() as session:
            count = session.execute(
                text("SELECT COUNT(*) FROM events WHERE type = 'forecast.shortfall'")
            ).scalar_one()
        assert count == 0


# --------------------------------------------------------------------------
# MCP: no range, no worst case in the headline, the budget
# --------------------------------------------------------------------------


def _mcp_estimated(
    client: TestClient,
    engine: Engine,
    *,
    name: str,
    amount: str,
    history: list[str],
    rrule: str = "FREQ=WEEKLY",
    dtstart: date | None = None,
) -> str:
    resp = client.post(
        "/schedules",
        json={
            "name": name,
            "account": "assets.checking",
            "category": "expenses.groceries",
            "rrule": rrule,
            "dtstart": (dtstart or today()).isoformat(),
            "amount_type": "estimated",
            "amount": amount,
            "estimate_basis": "rolling_avg_3",
            "payee": name,
        },
    )
    assert resp.status_code == 201, resp.text
    sid = str(resp.json()["id"])
    _settle_history(
        engine,
        sid,
        [(a, _past(i + 1)) for i, a in enumerate(history)],
        category_path="expenses.groceries",
    )
    client.post("/schedules/materialize")
    return sid


class TestMcp:
    def test_no_range_and_no_worst_case(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        client.post(
            "/categories",
            json={"name": "Salary", "type": "category_income", "path": "income.salary"},
        )
        _mcp_estimated(
            client,
            migrated_engine,
            name="Example Card payment",
            amount="-1000.00",
            history=["-900.00", "-1500.00"],
            rrule="FREQ=MONTHLY;INTERVAL=3",
            dtstart=today() + timedelta(days=2),
        )
        client.post(
            "/schedules",
            json={
                "name": "Gym",
                "account": "assets.checking",
                "category": "expenses.groceries",
                "rrule": "FREQ=WEEKLY",
                "amount": "-10.00",
            },
        )
        # seeded_tokens leaves checking at -695; the history took 2400 more.
        client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "income.salary",
                "amount": "4500.00",
                "date": _past(10).isoformat(),
                "status": "posted",
            },
        )
        got = _mcp_call_raw(
            live_server.url,
            seeded_tokens["reader"],
            "forecast_balance",
            {"account": "assets.checking", "days": 20},
        )
        data = got["structured"]
        (card,) = [e for e in data["events"] if e["name"] == "Example Card payment"]
        assert card["amount"] == "-1200.00"
        assert D(data["low"]["balance"]) >= 0
        assert "range" not in data["low"]
        assert all("range" not in e for e in data["events"])
        assert "could dip" not in got["text"]

        daily = json.loads(
            _read_resource(live_server.url, seeded_tokens["reader"], data["daily_uri"])["text"]
        )
        for day in daily["days"]:
            assert "low" not in day and "high" not in day
            assert all("basis" in e and "range" not in e for e in day["events"])

    def test_the_budget_holds_with_every_event_an_estimate(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        names = [
            "Northeastern Regional Electric Utility Monthly Service Charge",
            "Metropolitan Water and Sewer Authority Quarterly Billing Cycle",
            "Platinum Rewards Travel Credit Card Statement Balance Payment",
        ]
        for i, name in enumerate(names):
            _mcp_estimated(
                client,
                migrated_engine,
                name=name,
                amount=f"-{100 + i * 37}.25",
                history=[f"-{90 + i * 37}.10", f"-{125 + i * 37}.75", f"-{101 + i * 37}.33"],
            )
        got = _mcp_call_raw(
            live_server.url,
            seeded_tokens["reader"],
            "forecast_balance",
            {"account": "assets.checking", "days": 120},
        )
        data = got["structured"]
        size = len(json.dumps(data))
        assert size <= 1900  # _FORECAST_BUDGET_CHARS
        assert size / 4 < 500  # guardrail 6
        assert data["truncated"] is True and data["omitted"]["count"] > 0
        # The low plus the largest movements.
        assert len(data["events"]) >= 4
