"""The Today line reads the chart's forecast, with independent history paging."""

import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import timedelta
from decimal import Decimal
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from purser import db, matching, schedules
from purser.feed import sync_window
from purser.feed.sync_window import through_matching
from purser.ledger import register as register_read
from purser.ledger import tx_read
from purser.models import Connection
from tests import test_live, test_mcp
from tests.conftest import PinnedClock, today
from tests.test_agent_ui_live import _browser
from tests.test_charts import _chart, _get, _make, _row
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_schedules import _import_row

PATH = "assets.checking"
live_server = test_mcp.live_server
live_client = test_live.live_client


@pytest.fixture
def account(admin_client: TestClient) -> str:
    account_id = _make(
        admin_client, "/accounts", {"name": "Checking", "type": "checking", "path": PATH}
    )
    _make(
        admin_client,
        "/categories",
        {"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
    )
    _row(admin_client, PATH, "1000", today() - timedelta(days=1))
    return account_id


def _activity(client: TestClient, **params: object) -> dict:
    return _get(client, "/transactions", account=PATH, register_view="activity", **params)


def test_balance_steps_to_each_chart_point(
    admin_client: TestClient, account: str, migrated_engine: Engine
) -> None:
    client = admin_client
    billed = today() + timedelta(days=2)
    for on, amount, payee in (
        (today() - timedelta(days=3), "-25", "Late bill"),
        (today(), "-20", "Due today"),
        (billed, "-35", "First bill"),
        (billed, "-15", "Second bill"),
    ):
        _make(
            client,
            "/schedules",
            {
                "account": PATH,
                "category": "expenses.dining",
                "once": True,
                "dtstart": on.isoformat(),
                "amount": amount,
                "payee": payee,
                "autopost_policy": "wait_for_match",
            },
        )
    recorded = _import_row(
        migrated_engine,
        account_path=PATH,
        amount="-10",
        on=billed,
        payee="Future bank row",
        description="Future bank row",
        status="pending",
    )
    answer = _activity(client, register_section="ahead", forecast_days=30, limit=1)
    assert answer["total"] == len(answer["items"]) == 5
    assert not answer["has_more"]
    rows = answer["items"]
    assert [r["register_state"] for r in rows[-2:]] == ["planned", "late"]
    assert next(r for r in rows if r["id"] == recorded)["register_state"] == "future_recorded"
    opening = Decimal(answer["register"]["today_balance"])
    assert opening == Decimal("990")
    chart = _chart(client, account, history="off", forecast=30)
    points = {day["date"]: Decimal(day["value"]) for day in chart["points"] if day["forecast"]}
    first_by_day: dict[str, Decimal] = {}
    balance = opening
    for row in reversed(rows):
        if row["id"] != recorded:
            balance += Decimal(row["amount"])
        assert Decimal(row["projected_balance"]) == balance
        first_by_day[row["projected_balance_date"]] = balance
    assert first_by_day == {day: points[day] for day in first_by_day}

    filtered = _activity(
        client, register_section="ahead", forecast_days=30, q='payee:"Second bill"'
    )
    (bill,) = filtered["items"]
    assert bill["projected_balance"] == next(
        row["projected_balance"] for row in rows if row["id"] == bill["id"]
    )
    off = _activity(client, register_section="ahead", forecast_days=0)
    assert off["register"]["forecast_state"] == "off"
    assert [row["id"] for row in off["items"]] == [recorded]
    assert off["items"][0]["projected_balance"] is None

    legacy = _get(client, "/transactions", account=PATH, status="upcoming")
    annotated = _get(
        client, "/transactions", account=PATH, status="upcoming", register_view="annotated"
    )
    assert "register" not in legacy
    for row in annotated["items"]:
        assert row.pop("register_state")
    assert annotated == legacy
    late_id = rows[-1]["id"]
    detail = _get(client, f"/transactions/{late_id}", account=PATH, register_view="annotated")
    assert detail["register_state"] == "late" and detail["schedule_id"]
    assert "register_state" not in _get(client, f"/transactions/{late_id}", account=PATH)


def test_history_and_non_date_sort_skip_forecasting(
    admin_client: TestClient, account: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin_client
    _row(client, PATH, "-20", today() + timedelta(days=4), status="expected")
    _row(client, PATH, "10", today() - timedelta(days=2))

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("this register read waited for the forecast")

    monkeypatch.setattr(schedules, "forecast_account", forbidden)
    history = _activity(client, register_section="history", limit=1)
    assert history["total"] == 2 and history["has_more"]
    next_page = _activity(client, register_section="history", after=history["next_cursor"])
    assert not next_page["has_more"]
    assert next_page["items"][0]["id"] != history["items"][0]["id"]
    sorted_page = _activity(client, sort="amount", direction="asc", limit=1)
    assert sorted_page["total"] == 3
    assert sorted_page["register"]["today_index"] is None
    assert [Decimal(row["amount"]) for row in sorted_page["items"]] == [Decimal("-20")]
    assert "projected_balance" not in sorted_page["items"][0]
    selected = client.post(
        "/transactions/selection/totals",
        params={"account": PATH, "register_view": "activity", "forecast_days": 30},
        json={},
    )
    assert selected.status_code == 200 and selected.json()["count"] == 3
    assert _get(client, f"/accounts/{account}")["default_forecast_days"] == 30


def test_varying_occurrence_uses_its_window_and_steps_on_day_zero(
    admin_client: TestClient, account: str, live_server: LiveServer, pinned_clock: PinnedClock
) -> None:
    client = admin_client
    due = today() - timedelta(days=3)
    for on, payee, amount, recurrence in (
        (due, "Varying bill", "-30", {"rrule": "FREQ=WEEKLY;INTERVAL=4", "timing_varies": True}),
        (today() - timedelta(days=2), "Late water bill", "-20", {"once": True}),
        (today() - timedelta(days=1), "Late gas bill", "-10", {"once": True}),
    ):
        _make(
            client,
            "/schedules",
            {
                "account": PATH,
                "category": "expenses.dining",
                "dtstart": on.isoformat(),
                "payee": payee,
                "amount": amount,
                "autopost_policy": "wait_for_match",
                **recurrence,
            },
        )
    with db.get_sessionmaker()() as session:
        assert matching.late_expected_count(session) == 2

    ahead = _activity(client, register_section="ahead", forecast_days=30)
    day_zero = ahead["items"][-3:]
    assert [row["register_state"] for row in day_zero] == ["late", "late", "planned"]
    assert [row["projected_balance_date"] for row in day_zero] == [today().isoformat()] * 3
    opening = Decimal(ahead["register"]["today_balance"])
    balance = opening
    for row in reversed(day_zero):
        balance += Decimal(row["amount"])
        assert Decimal(row["projected_balance"]) == balance
    chart = _chart(client, account, history="off", forecast=30)
    today_point = next(point for point in chart["points"] if point["forecast"])
    assert today_point["date"] == today().isoformat()
    assert Decimal(today_point["value"]) == balance == opening - 60
    varying = day_zero[-1]
    assert varying["date"] == due.isoformat()
    annotated = _get(
        client, "/transactions", account=PATH, status="upcoming", register_view="annotated"
    )
    assert (
        next(row for row in annotated["items"] if row["id"] == varying["id"])["register_state"]
        == "planned"
    )
    for endpoint in (f"/transactions/{varying['id']}", "/transactions/selection"):
        detail = client.get(
            endpoint,
            params={
                "id": varying["id"],
                "account": PATH,
                "register_view": "annotated",
            },
        ).json()
        row = detail[0] if isinstance(detail, list) else detail
        assert row["register_state"] == "planned"

    token = client.post("/tokens", json={"name": "agent", "scopes": ["read"]}).json()["token"]
    (mcp,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "search_transactions",
                {
                    "account": PATH,
                    "register_view": "activity",
                    "register_section": "ahead",
                    "q": 'payee:"Varying bill"',
                    "forecast_days": 30,
                },
            )
        ],
    )
    mcp_row = next(row for row in mcp["items"] if row["id"] == varying["id"])
    assert mcp_row["register_state"] == "planned"
    assert mcp_row["projected_balance"] == varying["projected_balance"]

    pinned_clock.advance(timedelta(days=10))
    assert (
        _get(client, f"/transactions/{varying['id']}", register_view="annotated")["register_state"]
        == "planned"
    )
    pinned_clock.advance(timedelta(days=1))
    assert (
        _get(client, f"/transactions/{varying['id']}", register_view="annotated")["register_state"]
        == "late"
    )
    with db.get_sessionmaker()() as session:
        assert matching.late_expected_count(session) == 3


def test_oldest_first_search_reads_one_mixed_page(
    admin_client: TestClient, account: str, live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin_client
    _row(client, PATH, "-20", today() + timedelta(days=4), status="expected")
    calls: list[tuple[bool, bool]] = []
    search_page = tx_read._search_page

    def counted(*args, **kwargs):
        calls.append((kwargs.get("require_full", False), kwargs.get("history") is not None))
        return search_page(*args, **kwargs)

    monkeypatch.setattr(tx_read, "_search_page", counted)
    token = client.post("/tokens", json={"name": "agent", "scopes": ["read"]}).json()["token"]
    for days in (0, 30):
        query = {"direction": "asc", "q": "example", "forecast_days": days}
        rest = _activity(client, **query)
        assert calls == [(False, True)]
        calls.clear()
        (mcp,) = _mcp_call(
            live_server.url,
            token,
            [
                (
                    "search_transactions",
                    {
                        **query,
                        "account": PATH,
                        "register_view": "activity",
                    },
                )
            ],
        )
        assert calls == [(False, True)]
        calls.clear()
        assert rest["register"] == mcp["register"]
        assert rest["register"]["today_index"] == 1

    boundary = _activity(client, direction="asc", limit=2)
    assert boundary["register"]["today_index"] == 1
    assert calls == [(True, False), (False, True)]
    calls.clear()
    future = _activity(client, direction="asc", start=today() + timedelta(days=1))
    assert [row["register_state"] for row in future["items"]] == ["planned"]
    assert calls == [(False, True)]


def test_forecast_settlement_keeps_register_rows_available(
    admin_client: TestClient, account: str
) -> None:
    client = admin_client
    _row(client, PATH, "-20", today() + timedelta(days=4), status="expected")
    with through_matching():
        awaiting = _activity(client, register_section="ahead")
        assert awaiting["register"]["forecast_state"] == "updating"
        assert awaiting["items"][0]["projected_balance"] is None
        combined = _activity(client, direction="asc", limit=1)
        assert combined["register"]["today_index"] == 1
        assert combined["register"]["today_balance"] is None
        assert combined["register"]["forecast_state"] == "updating"
        assert client.get(f"/accounts/{account}/charts/balance?forecast=30").status_code == 503
    ready = _activity(client, register_section="ahead")
    assert ready["register"]["forecast_state"] == "ready"
    assert Decimal(ready["items"][0]["projected_balance"]) == Decimal("980")


def test_forecast_readers_share_the_snapshot_gate(
    admin_client: TestClient, account: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, second, release = Event(), Event(), Event()
    execute = Session.execute
    connection = sync_window._connection

    def hold_first_snapshot(session, statement, *args, **kwargs):
        if str(statement) == "SELECT pg_current_snapshot()" and not entered.is_set():
            entered.set()
            assert release.wait(15)
        return execute(session, statement, *args, **kwargs)

    def connect():
        if entered.is_set():
            second.set()
        return connection()

    monkeypatch.setattr(Session, "execute", hold_first_snapshot)
    monkeypatch.setattr(sync_window, "_connection", connect)
    with ThreadPoolExecutor(2) as pool:
        chart = pool.submit(admin_client.get, f"/accounts/{account}/charts/balance?forecast=30")
        assert entered.wait(15)
        ahead = pool.submit(_activity, admin_client, register_section="ahead")
        try:
            assert second.wait(15)
            with pytest.raises(TimeoutError):
                ahead.result(timeout=0.3)
        finally:
            release.set()
        assert chart.result(timeout=15).status_code == 200
        assert ahead.result(timeout=15)["register"]["forecast_state"] == "ready"


def test_unlock_pushes_the_settled_forecast_to_both_live_reads(
    admin_client: TestClient, account: str, live_client: TestClient
) -> None:
    _row(admin_client, PATH, "-15", today() + timedelta(days=1), status="expected")
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        test_live._ready(socket)
        with through_matching():
            socket.send_json(
                {
                    "type": "subscribe",
                    "id": "ahead",
                    "path": "/transactions",
                    "query": {
                        "account": PATH,
                        "register_view": "activity",
                        "register_section": "ahead",
                    },
                }
            )
            ahead = test_live._frame(socket, "ahead", "snapshot", "update")
            assert (
                ahead["status"] == 200 and ahead["body"]["register"]["forecast_state"] == "updating"
            )
            socket.send_json(
                {
                    "type": "subscribe",
                    "id": "chart",
                    "path": f"/accounts/{account}/charts/balance",
                    "query": {"forecast": 30},
                }
            )
            chart = test_live._frame(socket, "chart", "snapshot", "update")
            assert chart["status"] == 503
        ready = {}
        while set(ready) != {"ahead", "chart"}:
            event = socket.receive_json()
            if event["type"] == "update" and event["status"] == 200:
                ready[event["id"]] = event["body"]
        assert ready["ahead"]["register"]["forecast_state"] == "ready"
        assert ready["chart"]["forecast"] == 30


def test_waiting_rows_keep_their_history_place_with_forecast_off_and_on(
    admin_client: TestClient, account: str, migrated_engine: Engine
) -> None:
    client = admin_client
    imported = _import_row(
        migrated_engine,
        account_path=PATH,
        amount="-25",
        on=today() - timedelta(days=2),
        payee="Uncleared import",
        description="Uncleared import",
        status="expected",
    )
    fed = _make(
        client,
        "/accounts",
        {
            "name": "Bank checking",
            "type": "checking",
            "path": "assets.bank_checking",
        },
    )
    with db.get_sessionmaker().begin() as session:
        from purser.ledger import resolve_account

        connection = Connection(provider="simplefin")
        session.add(connection)
        session.flush()
        resolve_account(session, fed).connection_id = connection.id
    # An open manual entry whose date has passed while entry is still due.
    manual = _import_row(
        migrated_engine,
        account_path="assets.bank_checking",
        amount="-50",
        on=today() - timedelta(days=1),
        payee="Manual purchase",
        description="Manual purchase",
        status="expected",
        origin="human",
    )
    for account_id, row_id, expected_balance in [(account, imported, "975"), (fed, manual, "-50")]:
        legacy = _get(
            client, "/transactions", account=account_id, status=["pending", "posted", "unmatched"]
        )
        for days in (0, 30):
            query = {"account": account_id, "register_view": "activity", "forecast_days": days}
            history = _get(client, "/transactions", **query, register_section="history")
            ahead = _get(client, "/transactions", **query, register_section="ahead")
            whole = _get(client, "/transactions", **query)
            assert [row["id"] for row in history["items"]] == [row["id"] for row in legacy["items"]]
            assert all(row["id"] != row_id for row in ahead["items"])
            (row,) = [row for row in whole["items"] if row["id"] == row_id]
            assert row["register_state"] == "waiting"
            assert row["balance"] is None
            if days:
                assert Decimal(ahead["register"]["today_balance"]) == Decimal(expected_balance)
        (selected,) = client.get(
            "/transactions/selection", params={"id": row_id, "register_view": "annotated"}
        ).json()
        assert selected["register_state"] == "waiting"


def test_mcp_shares_point_values_and_pages_to_budget(
    admin_client: TestClient, account: str, live_server: LiveServer
) -> None:
    client = admin_client
    _row(client, PATH, "-1", today() - timedelta(days=2))
    for days in range(1, 11):
        _row(client, PATH, "-20", today() + timedelta(days=days), status="expected")
    _make(
        client,
        "/schedules",
        {
            "account": PATH,
            "category": "expenses.dining",
            "rrule": "FREQ=WEEKLY",
            "payee": "Example weekly bill",
            "dtstart": (today() + timedelta(days=14)).isoformat(),
            "amount": "-1",
        },
    )
    params = {
        "account": PATH,
        "register_view": "activity",
        "register_section": "ahead",
        "forecast_days": 90,
    }
    token = client.post("/tokens", json={"name": "my-agent", "scopes": ["read"]}).json()["token"]
    (first,) = _mcp_call(live_server.url, token, [("search_transactions", params)])
    rest = _get(client, "/transactions", **params)
    assert rest["register"]["forecast_only_count"] > 0
    assert first["register"] == rest["register"]
    assert first["total"] == rest["total"]
    assert len(json.dumps(first)) <= 1900
    assert 0 < first["next_offset"] < first["total"]
    (second,) = _mcp_call(
        live_server.url,
        token,
        [("search_transactions", {**params, "offset": first["next_offset"]})],
    )
    for row, expected in zip(first["items"] + second["items"], rest["items"], strict=False):
        for key in ("id", "register_state", "projected_balance", "projected_balance_date"):
            assert row[key] == expected[key]
    (sorted_legacy,) = _mcp_call(
        live_server.url,
        token,
        [("search_transactions", {"account": PATH, "sort": "amount", "direction": "asc"})],
    )
    assert [Decimal(row["amount"]) for row in sorted_legacy["items"]] == [
        Decimal("-1"),
        Decimal("1000"),
    ]


def test_date_order_pages_through_the_today_line(
    admin_client: TestClient, account: str, migrated_engine: Engine, live_server: LiveServer
) -> None:
    client = admin_client
    _row(client, PATH, "25", today() - timedelta(days=6))
    _import_row(
        migrated_engine,
        account_path=PATH,
        amount="-5",
        on=today(),
        payee="Waiting import",
        description="Water",
        status="expected",
    )
    for days, amount, payee in (
        (-4, "-10", "Water late"),
        (0, "-20", "Water today"),
        (2, "-30", "Water next"),
        (4, "-40", "Water later"),
    ):
        _make(
            client,
            "/schedules",
            {
                "account": PATH,
                "category": "expenses.dining",
                "once": True,
                "dtstart": (today() + timedelta(days=days)).isoformat(),
                "amount": amount,
                "payee": payee,
                "autopost_policy": "wait_for_match",
            },
        )
    asc = {"direction": "asc", "forecast_days": 30}
    pages = [_activity(client, **asc, offset=offset, limit=2) for offset in (0, 2, 4, 6)]
    assert [page["register"]["today_index"] for page in pages] == [None, 1, None, None]
    assert [page["register"]["today_balance"] for page in pages] == [None, "1020.0000", None, None]
    rows = [row for page in pages for row in page["items"]]
    assert [row["register_state"] for row in rows] == [
        "recorded",
        "recorded",
        "waiting",
        "late",
        "planned",
        "planned",
        "planned",
    ]
    assert [row["payee"] for row in rows[2:]] == [
        "Waiting import",
        "Water late",
        "Water today",
        "Water next",
        "Water later",
    ]
    assert [Decimal(row["projected_balance"]) for row in rows[3:]] == [
        Decimal("1010"),
        Decimal("990"),
        Decimal("960"),
        Decimal("920"),
    ]
    exact = _activity(client, **asc, limit=3, include_total=False)
    assert exact["has_more"] and exact["register"]["today_index"] == len(exact["items"]) == 3
    assert _activity(client, **asc, offset=3, limit=3)["register"]["today_index"] is None

    # The newest-first combined cursor also crosses the seam, even though the
    # date of the late bill is earlier than the history rows it precedes.
    desc = _activity(client, limit=4)
    assert desc["register"]["today_index"] == 4
    following = _activity(client, after=desc["next_cursor"])
    assert following["register"]["today_index"] is None
    assert [row["id"] for row in desc["items"] + following["items"]] == [
        row["id"] for row in reversed(rows)
    ]
    filtered = _activity(client, **asc, q="water", limit=2)
    assert filtered["register"]["today_index"] == 1
    assert [row["payee"] for row in filtered["items"]] == ["Waiting import", "Water late"]

    token = client.post("/tokens", json={"name": "agent", "scopes": ["read"]}).json()["token"]
    (compact,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "search_transactions",
                {**asc, "register_view": "activity", "account": PATH, "offset": 2, "limit": 2},
            )
        ],
    )
    assert compact["register"] == pages[1]["register"]
    assert [row["id"] for row in compact["items"]] == [row["id"] for row in pages[1]["items"]]


def test_old_history_pages_skip_all_forecast_work(
    admin_client: TestClient, account: str, live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    for days in range(2, 7):
        _row(admin_client, PATH, "10", today() - timedelta(days=days))
    _row(admin_client, PATH, "-25", today() + timedelta(days=2), status="expected")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a page wholly in old history computed a forecast")

    monkeypatch.setattr(register_read, "read_forecast", forbidden)
    monkeypatch.setattr(register_read, "start_forecast_snapshot", forbidden)
    options = {"direction": "asc", "limit": 2}
    legacy = _get(
        admin_client,
        "/transactions",
        account=account,
        status=["pending", "posted", "unmatched"],
        **options,
    )
    ids = [row["id"] for row in legacy["items"]]
    token = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read"]}).json()["token"]
    for days in (0, 30, 365):
        query = {**options, "forecast_days": days}
        rest = _activity(admin_client, **query)
        (mcp,) = _mcp_call(
            live_server.url,
            token,
            [("search_transactions", {**query, "account": PATH, "register_view": "activity"})],
        )
        assert (
            rest["register"]
            == mcp["register"]
            == {
                "today": today().isoformat(),
                "forecast_days": days,
                "forecast_state": None,
                "forecast_only_count": None,
                "today_balance": None,
                "today_index": None,
            }
        )
        assert rest["total"] == mcp["total"] == legacy["total"] + int(days > 0)
        assert [row["id"] for row in rest["items"]] == [row["id"] for row in mcp["items"]] == ids
