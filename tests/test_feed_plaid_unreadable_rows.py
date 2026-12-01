# ruff: noqa: F811  (the plaid fixture, re-exported from the sibling module)
"""Plaid answers Purser cannot store, and the dates no ledger row may carry
(#1013, the 2026.12.0 security review of #688 slice 2: L1 to L4).

L1: a row with text Postgres cannot store (a NUL, a lone surrogate) or a
date out of range is skipped alone and counted; a security with such text
is left out of the catalog; an Item or holdings answer with it fails the
sync on the worded path; an answer nested too deep is no JSON Purser reads;
and anything else that escapes while an answer is imported fails the sync
on the worded path, logged with its traceback. L2: the date arithmetic on
ledger dates cannot overflow, and a person's or an agent's row takes a date
between 1900 and 2100 only. L3: a database error's text never holds its
bound values. L4: no symbol carries Plaid's security id. Also #996 item 2:
a Plaid sync that failed counts toward the daily limit.

No test reaches Plaid (``tests/plaid_fake.py``); every figure is synthetic."""

import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from purser import ledger
from purser.core import ledger as core
from purser.feed import importer, service
from purser.feed.providers import plaid as plaid_provider
from purser.models import (
    BrokerageOpeningCash,
    Connection,
    Event,
    PlaidItem,
    RawFetch,
)
from tests import plaid_fake as fake
from tests.conftest import today
from tests.test_feed_plaid_history import (  # noqa: F401 (the plaid fixture)
    holdings_with_cash,
    movements_of,
    plaid,
    postings_total,
    rows_of,
    sync,
)
from tests.test_feed_plaid_history_fixes import buy, div, linked
from tests.test_mcp import seeded_tokens  # noqa: F401 (fixture re-export)


def _events(session: Session, connection: Connection, type_: str = "sync.failed") -> list[Event]:
    return list(
        session.execute(
            select(Event).where(Event.entity_id == connection.id, Event.type == type_)
        ).scalars()
    )


def _raws(session: Session, connection: Connection) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(RawFetch)
            .where(RawFetch.connection_id == connection.id)
        )
        or 0
    )


def _answer_rows(plaid: fake.FakePlaid, rows: list[dict[str, Any]], **page: Any) -> None:
    """One whole page holding ``rows`` whatever their dates (the fake's own
    history handler keeps only the rows inside the asked window)."""
    body = fake.history_body(rows)
    body.update(page)
    plaid.answer("/investments/transactions/get", body)


def _with(row: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {**row, **fields}


# ---------------------------------------------------------------------------
# L1: one row Purser cannot store is skipped alone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "bad"),
    [
        ("name_lone_surrogate", lambda: _with(div("bad", 30, "-5"), name="DIV \ud800")),
        (
            "id_lone_surrogate",
            lambda: _with(div("bad", 30, "-5"), investment_transaction_id="itx-\ud800"),
        ),
        ("name_nul_on_a_trade", lambda: _with(buy("bad", 30), name="BUY\x00")),
        ("subtype_nul_on_a_trade", lambda: _with(buy("bad", 30), subtype="bu\x00y")),
        ("currency_nul_on_a_trade", lambda: _with(buy("bad", 30), iso_currency_code="US\x00D")),
        ("security_id_nul_on_a_trade", lambda: _with(buy("bad", 30), security_id="sec-\x00")),
        (
            "cancel_target_lone_surrogate",
            lambda: fake.inv_tx(
                "bad",
                on=today() - timedelta(days=20),
                type_="cancel",
                amount="-30",
                quantity="3",
                security_id="sec-aaax",
                name="CANCEL",
                cancels="itx-\ud800",
            ),
        ),
        (
            "datetime_before_the_first_day",
            lambda: _with(buy("bad", 30), transaction_datetime="0001-01-01T00:00:00+14:00"),
        ),
        (
            "datetime_after_the_last_day",
            lambda: _with(buy("bad", 30), transaction_datetime="9999-12-31T23:59:59-14:00"),
        ),
        ("dated_year_1", lambda: _with(div("bad", 30, "-5"), date="0001-01-01")),
        ("dated_year_9999", lambda: _with(div("bad", 30, "-5"), date="9999-12-31")),
        ("dated_1899", lambda: _with(div("bad", 30, "-5"), date="1899-12-31")),
    ],
)
def test_a_row_purser_cannot_store_is_skipped_alone(
    plaid: fake.FakePlaid, db_session: Session, label: str, bad: Any
) -> None:
    """Each crashed the whole sync before (a 500, nothing archived, no
    ``sync.failed``, the link still ``active``, that sync's holdings lost):
    now the row is skipped and counted, the answer stays whole, the other
    rows land and the holdings and true-up of the same sync stand."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    _answer_rows(plaid, [div("ok", 20, "-7"), bad()])
    r = sync(db_session, connection)
    history = r["investment_history"]
    assert history["status"] == "listed", history
    assert history["skipped"] == {"unreadable_field": 1}, history
    assert [t.description for t in rows_of(db_session, ira)] == ["DIV ok"]
    assert movements_of(db_session, ira) == []
    assert postings_total(db_session, ira) == Decimal("10")
    assert connection.status == "active" and _events(db_session, connection) == []
    assert sync(db_session, connection)["imported"] == 0  # and the next sync too


def test_a_security_with_text_purser_cannot_store_is_left_out_of_the_catalog(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """A NUL in a catalog security's ticker: the security is left out (as
    for any unreadable field), the movement naming it is recorded under a
    symbol that is not Plaid's id, and nothing crashes."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    row = _with(buy("b", 30), security_id="sec-cccx")
    page = fake.history_body([row])
    page["securities"] = [
        *page["securities"],
        fake.security("sec-cccx", name="Example Other Fund", ticker_symbol="CC\x00X"),
    ]
    plaid.answer("/investments/transactions/get", page)
    r = sync(db_session, connection)
    assert r["investment_history"]["status"] == "listed", r["investment_history"]
    (moved,) = movements_of(db_session, ira)
    assert moved.symbol.startswith("UNKNOWN #") and "cccx" not in moved.symbol
    assert moved.security_ref == "sec-cccx"


def _nested_inside(body: dict[str, Any], depth: int = 5_000) -> str:
    """``body`` as JSON with one more key whose value nests ``depth`` deep:
    the shape that ended in a RecursionError past the parse."""
    text = fake.dumps(body)
    return text[:-1] + ', "x-deep": ' + "[" * depth + "]" * depth + "}"


@pytest.mark.parametrize("status", [200, 400])
def test_a_page_nested_too_deep_fails_the_history_not_the_sync(
    plaid: fake.FakePlaid, db_session: Session, status: int
) -> None:
    """A RecursionError before (a success or an error page nested thousands
    deep): now no JSON Purser reads, so the history of that sync fails and
    is backed off while the holdings and the true-up stand."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    page = (
        fake.history_body([div("a", 40, "-100")])
        if status == 200
        else fake.error_body("API_ERROR", "INTERNAL_SERVER_ERROR")
    )
    plaid.answer("/investments/transactions/get", _nested_inside(page), status=status)
    r = sync(db_session, connection)
    assert r["investment_history"]["status"] == "failed", r["investment_history"]
    assert postings_total(db_session, ira) == Decimal("10")
    assert connection.status == "active" and _events(db_session, connection) == []
    item = db_session.get(PlaidItem, connection.id)
    assert item is not None and item.history_retry_after is not None


def test_parse_bounds_the_nesting() -> None:
    from purser.feed import plaid

    assert plaid.parse("[" * plaid.MAX_DEPTH + "]" * plaid.MAX_DEPTH) is not None
    for depth in (plaid.MAX_DEPTH + 1, 5_000, 300_000):
        with pytest.raises(ValueError, match="nested too deeply"):
            plaid.parse("[" * depth + "]" * depth)
    with pytest.raises(ValueError):
        plaid.parse('{"a": ' * 2_000 + "1" + "}" * 2_000)


def _holdings_with(mutate: Any) -> dict[str, Any]:
    body = fake.holdings_body()
    mutate(body)
    return body


def _ira(body: dict[str, Any]) -> dict[str, Any]:
    return next(a for a in body["accounts"] if a["account_id"] == "acct-ira")


def _aaax(body: dict[str, Any]) -> dict[str, Any]:
    return next(s for s in body["securities"] if s["security_id"] == "sec-aaax")


@pytest.mark.parametrize(
    ("label", "endpoint", "body"),
    [
        (
            "holdings_ticker_nul",
            "/investments/holdings/get",
            lambda: _holdings_with(lambda b: _aaax(b).update(ticker_symbol="AA\x00AX")),
        ),
        (
            "account_name_nul",
            "/investments/holdings/get",
            lambda: _holdings_with(lambda b: _ira(b).update(name="Example\x00IRA")),
        ),
        (
            "account_name_lone_surrogate",
            "/investments/holdings/get",
            lambda: _holdings_with(lambda b: _ira(b).update(name="Example IRA \ud800")),
        ),
        (
            "holdings_nested_too_deep",
            "/investments/holdings/get",
            lambda: _nested_inside(fake.holdings_body()),
        ),
        (
            "item_institution_nul",
            "/item/get",
            lambda: {**fake.item_body(), "request_id": "req\x00"},
        ),
    ],
)
def test_an_answer_read_whole_with_text_purser_cannot_store_fails_the_sync_worded(
    plaid: fake.FakePlaid, db_session: Session, label: str, endpoint: str, body: Any
) -> None:
    """The Item and holdings answers are read whole (#961): text Postgres
    cannot store anywhere in them (a ticker, an account name) fails the sync
    on its worded path, as a number out of range does: status ``error``,
    one ``sync.failed`` in Purser's words, nothing archived. Before, the
    sync crashed outside it (a DataError, a RecursionError)."""
    connection = new_link_mapped(db_session)
    before = _raws(db_session, connection)
    plaid.answer(endpoint, body())
    with pytest.raises(service.FeedError, match="sync failed: Plaid") as exc:
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    db_session.commit()
    assert "INVALID_RESPONSE" in str(exc.value)
    assert connection.status == "error" and _raws(db_session, connection) == before
    (failed,) = _events(db_session, connection)
    assert "\x00" not in failed.payload["error"] and "Example" not in failed.payload["error"]
    plaid.answer(endpoint, fake.item_body() if endpoint == "/item/get" else fake.holdings_body())
    sync(db_session, connection)
    assert connection.status == "active"


def new_link_mapped(session: Session) -> Connection:
    connection, _ira, _k = linked(session)
    return connection


# ---------------------------------------------------------------------------
# L1 (c): the outer net under the import
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: Any) -> None:
            self.lines.append((level, event, fields))

        return record


@pytest.mark.parametrize("kind", ["crash", "integrity"])
def test_anything_that_escapes_the_import_fails_the_sync_worded_and_logged(
    plaid: fake.FakePlaid, db_session: Session, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """An exception nothing words, raised while a Plaid answer is imported,
    fails the sync on the normal path (status ``error``, ``sync.failed`` in
    Purser's words, the history backed off, nothing of the answer kept, the
    archive included) and is logged at error level with its traceback; a
    database integrity error is logged under its own message. The next sync
    imports again."""
    from sqlalchemy.exc import IntegrityError

    connection, ira, _k = linked(db_session)
    raws = _raws(db_session, connection)
    item = db_session.get(PlaidItem, connection.id)
    assert item is not None
    partial = item.history_partial_count
    recorder = _Recorder()
    monkeypatch.setattr(service, "log", recorder)
    real = importer.import_fetch

    def broken(session: Session, raw: Any, **kwargs: Any) -> Any:
        real(session, raw, **kwargs)  # something was written: it must not stay
        if kind == "integrity":
            raise IntegrityError("INSERT INTO x", {}, Exception("duplicate key"))
        raise RuntimeError("a bug, with provider text in it: CANARY-NOT-IN-THE-EVENT")

    monkeypatch.setattr(importer, "import_fetch", broken)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    plaid.history([div("a", 40, "-100")])
    with pytest.raises(service.FeedError) as exc:
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    db_session.commit()
    assert str(exc.value) == f"sync failed: {service.PLAID_IMPORT_FAILED}"
    assert connection.status == "error"
    assert _raws(db_session, connection) == raws  # nothing of the answer kept
    assert rows_of(db_session, ira) == [] and db_session.get(BrokerageOpeningCash, ira.id) is None
    (failed,) = _events(db_session, connection)
    assert failed.payload == {"error": service.PLAID_IMPORT_FAILED, "provider": "plaid"}
    db_session.refresh(item)
    assert item.history_partial_count == partial + 1 and item.history_retry_after is not None
    (line,) = [entry for entry in recorder.lines if entry[0] == "error"]
    _level, event, fields = line
    assert fields["exc_info"] is not None and fields["connection_id"] == str(connection.id)
    if kind == "integrity":
        assert "database constraint" in event and fields["error_class"] == "IntegrityError"
    else:
        assert "could not import" in event and fields["error_class"] == "RuntimeError"

    monkeypatch.setattr(importer, "import_fetch", real)
    item.history_retry_after = None
    db_session.commit()
    r = sync(db_session, connection)
    assert r["investment_history"]["status"] == "listed"
    assert connection.status == "active" and len(rows_of(db_session, ira)) == 1


# ---------------------------------------------------------------------------
# #996 item 2: a failed Plaid sync counts toward the daily limit
# ---------------------------------------------------------------------------


def test_failed_syncs_count_toward_the_daily_limit(
    plaid: fake.FakePlaid, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forty syncs against a rate-limited link made forty Plaid calls and
    forty ``sync.failed`` events: a failed sync archives nothing, and only
    archived fetches were counted. Lowered from 24 to keep it fast."""
    from purser.feed import simplefin

    monkeypatch.setattr(simplefin, "BRIDGE_MAX_FETCHES_PER_DAY", 3)
    connection = fake_link(db_session)
    plaid.answer(
        "/item/get",
        fake.error_body("RATE_LIMIT_EXCEEDED", "RATE_LIMIT"),
        status=429,
    )
    for _ in range(3):
        with pytest.raises(service.FeedError, match="slow down"):
            service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
    calls = plaid.count("/item/get")
    with pytest.raises(service.FeedError, match=r"Plaid sync limit reached \(3 syncs/day"):
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    db_session.commit()
    assert plaid.count("/item/get") == calls
    assert len(_events(db_session, connection)) == 3


def fake_link(session: Session) -> Connection:
    from tests.test_feed_plaid_sync import new_link

    return new_link(session)


# ---------------------------------------------------------------------------
# L2: no date a row may carry stops a link; hand entries stay in range
# ---------------------------------------------------------------------------


def test_days_before_never_overflows() -> None:
    assert core.days_before(date(2026, 3, 1)) == date(2026, 2, 28)
    assert core.days_before(date(2026, 3, 1), 90) == date(2025, 12, 1)
    assert core.days_before(date.min) == date.min
    assert core.days_before(date.min + timedelta(days=1)) == date.min
    assert core.days_before(date.min + timedelta(days=30), 90) == date.min
    assert core.date_in_range(core.EARLIEST_DATE) and core.date_in_range(core.LATEST_DATE)
    assert not core.date_in_range(core.days_before(core.EARLIEST_DATE))
    assert not core.date_in_range(core.LATEST_DATE + timedelta(days=1))


def test_a_row_dated_year_1_no_longer_stops_the_link(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """A row dated 0001-01-01 on an account whose opening cash is anchored
    on the broker's figure (one a database can hold from before the dates
    were bounded): every sync crashed in the opening cash's arithmetic (the
    day before the earliest row) until the row was moved. Now the entry is
    clamped and the sync succeeds."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    plaid.history([div("a", 40, "-100")])
    sync(db_session, connection)
    opening = db_session.get(BrokerageOpeningCash, ira.id)
    assert opening is not None and opening.anchor == "broker"
    fees = ledger.ensure_category_path(db_session, "expenses.year_one", actor_token_id=None)
    ledger.create_flat_transaction(
        db_session,
        account_ref=str(ira.id),
        category_ref=str(fees.id),
        amount=Decimal("-1"),
        date=date.min,
        requested_status=core.Status.POSTED,
        token=None,  # a system write: what an older database can hold
    )
    db_session.commit()
    sync(db_session, connection)
    assert connection.status == "active"
    assert postings_total(db_session, ira) == Decimal("10")


@pytest.mark.parametrize("day", ["0001-01-01", "1899-12-31", "2101-01-01", "9999-12-31"])
def test_a_person_or_agent_cannot_enter_a_date_outside_1900_to_2100(
    admin_client: Any, db_session: Session, day: str
) -> None:
    """``POST /transactions`` answered 201 for a row dated 0001-01-01 (a
    read+write token). Every way a person or an agent enters or moves a row
    now refuses a date outside the ledger's with a worded 422: the flat
    form, a transfer and an edit of the date."""
    for name in ("checking", "savings"):
        ledger.create_account(
            db_session,
            name=f"Dates {name}",
            type_="checking",
            path=f"assets.dates_{name}",
            actor_token_id=None,
        )
    category = ledger.ensure_category_path(db_session, "expenses.dates", actor_token_id=None)
    db_session.commit()
    checking, savings = "assets.dates_checking", "assets.dates_savings"
    token = admin_client.post("/tokens", json={"name": "writer", "scopes": ["read", "write"]})
    assert token.status_code in (200, 201), token.text
    auth = {"Authorization": f"Bearer {token.json()['token']}"}
    body = {"account": checking, "category": str(category.path), "amount": "-5", "date": day}
    r = admin_client.post("/transactions", json=body, headers=auth)
    assert r.status_code == 422, r.text
    assert "between 1900-01-01 and 2100-12-31" in r.text
    r = admin_client.post(
        "/transactions/transfer",
        json={"from_account": checking, "to_account": savings, "amount": "5", "date": day},
        headers=auth,
    )
    assert r.status_code == 422 and "between 1900-01-01" in r.text, r.text
    ok = admin_client.post(
        "/transactions", json={**body, "date": today().isoformat()}, headers=auth
    )
    assert ok.status_code == 201, ok.text
    r = admin_client.patch(f"/transactions/{ok.json()['id']}", json={"date": day}, headers=auth)
    assert r.status_code == 422 and "between 1900-01-01" in r.text, r.text
    for edge in ("1900-01-01", "2100-12-31"):
        r = admin_client.post("/transactions", json={**body, "date": edge}, headers=auth)
        assert r.status_code == 201, r.text


@pytest.fixture(scope="module")
def live_server(migrated_engine: Any) -> Iterator[Any]:
    from tests.test_mcp import LiveServer

    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.mark.parametrize("day", ["0001-01-01", "2101-01-01"])
def test_an_agent_cannot_enter_a_date_outside_1900_to_2100_over_mcp(
    seeded_tokens: dict[str, str], live_server: Any, day: str
) -> None:
    """MCP ``create_transaction`` takes the same ledger check as REST."""
    from tests.test_mcp import _mcp_call

    (result,) = _mcp_call(
        live_server.url,
        seeded_tokens["operator"],
        [
            (
                "create_transaction",
                {
                    "account": "assets.checking",
                    "category": "expenses.groceries",
                    "amount": "-5.00",
                    "date_": day,
                },
            )
        ],
    )
    assert "between 1900-01-01 and 2100-12-31" in result.get("error", ""), result


def test_the_file_readers_take_the_same_dates() -> None:
    from purser.core import csv_import, qif

    with pytest.raises(qif.QifParseError, match="outside 1900 to 2100"):
        qif.parse_date("12/31/1899")
    with pytest.raises(qif.QifParseError, match="outside 1900 to 2100"):
        qif.parse_date("1/1/2101")
    assert qif.parse_date("1/1/1900") == date(1900, 1, 1)
    with pytest.raises(csv_import.CsvParseError, match="outside 1900 to 2100"):
        csv_import._parse_date("0001-01-01", "mdy")
    with pytest.raises(csv_import.CsvParseError, match="outside 1900 to 2100"):
        csv_import._parse_date("1/1/2150", "mdy")
    assert csv_import._parse_date("2100-12-31", "mdy") == date(2100, 12, 31)
    from purser.core import quicken_mac

    assert (quicken_mac.EARLIEST_DATE, quicken_mac.LATEST_DATE) == (
        core.EARLIEST_DATE,
        core.LATEST_DATE,
    )


# ---------------------------------------------------------------------------
# L3: a database error's text holds no bound value
# ---------------------------------------------------------------------------


def test_a_database_error_names_no_bound_value(db_session: Session) -> None:
    """The "scheduled sync crashed" line held a failing insert's parameters:
    a trade's amount, quantity and price and Plaid's security id."""
    from sqlalchemy.exc import DBAPIError

    import purser.db

    assert purser.db.get_engine().hide_parameters is True
    with pytest.raises(DBAPIError) as exc:
        db_session.execute(text("SELECT CAST(:v AS text)"), {"v": "SECRET-4321.09\x00"})
    db_session.rollback()
    assert "SECRET-4321.09" not in str(exc.value) and "[parameters" not in str(exc.value)


# ---------------------------------------------------------------------------
# L4: no symbol carries Plaid's security id
# ---------------------------------------------------------------------------


def test_an_unnamed_security_is_unknown_and_its_tag_not_its_id(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """A security with no ticker and no name: its holding's and its
    movement's symbol is ``UNKNOWN`` and a short keyed tag, never Plaid's
    id; two such securities stay apart, and the same one keeps its symbol."""
    connection, ira, _k = linked(db_session)
    body = holdings_with_cash(Decimal("10"))
    body["securities"] += [fake.security("sec-anon-1"), fake.security("sec-anon-2")]
    body["holdings"] += [
        fake.holding("acct-ira", "sec-anon-1", "1", "2", "2"),
        fake.holding("acct-ira", "sec-anon-2", "1", "3", "3"),
    ]
    ira_body = _ira(body)
    ira_body["balances"]["current"] = ira_body["balances"]["current"] + 5
    plaid.answer("/investments/holdings/get", body)
    plaid.history([_with(buy("b", 30), security_id="sec-anon-3")])
    sync(db_session, connection)
    symbols = {
        s
        for (s,) in db_session.execute(
            text("SELECT DISTINCT symbol FROM holdings_snapshots WHERE account_id = :a"),
            {"a": ira.id},
        )
    }
    unnamed = sorted(s for s in symbols if s.startswith("UNKNOWN #"))
    assert len(unnamed) == 2 and not any("anon" in s for s in symbols), symbols
    (moved,) = movements_of(db_session, ira)
    assert moved.symbol.startswith("UNKNOWN #") and moved.symbol not in unnamed
    assert moved.security_ref == "sec-anon-3"
    assert plaid_provider.unnamed_symbol("sec-anon-3") == moved.symbol


# ---------------------------------------------------------------------------
# Re-test follow-ups: no row quoted by a logged database error
# ---------------------------------------------------------------------------

SEEDED_ROW_VALUE = "SECID-seeded-row -9876.5400"


def _refused_row(session: Session) -> Exception:
    """A real CHECK violation whose DETAIL quotes the refused row (the bound
    value is hidden by the engine, PostgreSQL's own message is not)."""
    from sqlalchemy.exc import IntegrityError

    session.execute(
        text(
            "CREATE TEMP TABLE IF NOT EXISTS secret_probe "
            "(v text CONSTRAINT secret_probe_v CHECK (v NOT LIKE 'SECID%'))"
        )
    )
    with pytest.raises(IntegrityError) as exc, session.begin_nested():
        session.execute(text("INSERT INTO secret_probe (v) VALUES (:v)"), {"v": SEEDED_ROW_VALUE})
    assert SEEDED_ROW_VALUE in str(exc.value)  # what the log must never get
    return exc.value


def test_a_logged_database_error_never_quotes_the_row(
    db_session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    """A constraint violation's DETAIL ("Failing row contains (...)") is left
    out of every log line, structlog's and the stdlib's (uvicorn and the
    scheduler log through it); the SQLSTATE, the constraint, the table and
    the statement stay."""
    import io
    import logging

    import structlog

    from purser.logging import DatabaseErrorFilter, configure_logging

    refused = _refused_row(db_session)
    db_session.rollback()
    configure_logging("INFO")
    assert all(
        any(isinstance(f, DatabaseErrorFilter) for f in h.filters)
        for h in logging.getLogger().handlers
    )
    structlog.get_logger("purser.test.db").error("a job failed", exc_info=refused)
    out = capsys.readouterr().out
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(DatabaseErrorFilter())
    stdlib = logging.getLogger("purser.test.db.stdlib")
    stdlib.propagate = False
    stdlib.addHandler(handler)
    stdlib.error("Exception in ASGI application", exc_info=refused)
    stdlib.removeHandler(handler)
    for written in (out, stream.getvalue()):
        assert "a job failed" in written or "ASGI" in written
        assert "SECID-seeded" not in written and "9876.54" not in written, written
        assert "Failing row" not in written and "DETAIL" not in written, written
        assert "23514" in written and "secret_probe_v" in written, written
        assert "INSERT INTO secret_probe" in written, written


def test_a_logged_connection_failure_says_what_failed() -> None:
    """A connection the driver could not make has no SQLSTATE: the log keeps
    the driver's own first line (host and port), so "the database is down"
    does not read like every other failure; never the password."""
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError

    from purser.logging import database_error_text

    wrong = "not-the-right-one"
    engine = create_engine(
        f"postgresql+psycopg://purser:{wrong}@127.0.0.1:1/purser?connect_timeout=3",
        hide_parameters=True,
    )
    with pytest.raises(OperationalError) as exc, engine.connect():
        pass
    engine.dispose()
    written = database_error_text(exc.value)
    assert written is not None
    assert "message: connection failed" in written and '"127.0.0.1", port 1' in written, written
    assert "left out" not in written and wrong not in written, written
    assert len(written.splitlines()[-1]) < 500, written  # the first line only, bounded


def test_a_logged_undefined_column_names_the_column(db_session: Session) -> None:
    """A schema older than the code (class 42): PostgreSQL's primary message
    names the column, which is an object, never a value."""
    from sqlalchemy.exc import ProgrammingError

    from purser.logging import database_error_text

    with pytest.raises(ProgrammingError) as exc, db_session.begin_nested():
        db_session.execute(
            text("SELECT no_such_column_q7 FROM accounts WHERE name = :v"),
            {"v": SEEDED_ROW_VALUE},
        )
    db_session.rollback()
    written = database_error_text(exc.value)
    assert written is not None
    assert "42703" in written, written
    assert 'message: column "no_such_column_q7" does not exist' in written, written
    assert "SECID-seeded" not in written and "9876.54" not in written, written


def test_a_logged_data_exception_still_shows_no_value(db_session: Session) -> None:
    """Class 22 quotes the refused value in its primary message (``invalid
    input syntax for type uuid: "..."``), so that message stays out."""
    from sqlalchemy.exc import DataError

    from purser.logging import database_error_text

    with pytest.raises(DataError) as exc, db_session.begin_nested():
        db_session.execute(text("SELECT CAST(:v AS uuid)"), {"v": SEEDED_ROW_VALUE})
    db_session.rollback()
    assert SEEDED_ROW_VALUE in str(exc.value.orig)  # what the log must never get
    written = database_error_text(exc.value)
    assert written is not None
    assert "22P02" in written and "the database's message is left out of the log" in written
    assert "message:" not in written, written
    assert "SECID-seeded" not in written and "9876.54" not in written, written


def test_the_outer_net_logs_a_refused_row_without_quoting_it(
    plaid: fake.FakePlaid,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The reviewer's case: a constraint violation inside a Plaid import is
    logged by the outer net with its traceback, never with the row."""
    import structlog

    from purser.logging import configure_logging

    connection, _ira, _k = linked(db_session)
    real = importer.import_fetch

    def violating(session: Session, raw: Any, **kwargs: Any) -> Any:
        real(session, raw, **kwargs)
        session.execute(
            text(
                "CREATE TEMP TABLE IF NOT EXISTS secret_probe "
                "(v text CONSTRAINT secret_probe_v CHECK (v NOT LIKE 'SECID%'))"
            )
        )
        session.execute(text("INSERT INTO secret_probe (v) VALUES (:v)"), {"v": SEEDED_ROW_VALUE})

    monkeypatch.setattr(importer, "import_fetch", violating)
    configure_logging("INFO")
    monkeypatch.setattr(service, "log", structlog.get_logger("purser.feed.service"))
    capsys.readouterr()
    with pytest.raises(service.FeedError):
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
    db_session.commit()
    out = capsys.readouterr().out
    assert "refused by a database constraint" in out and "secret_probe_v" in out, out
    assert "SECID-seeded" not in out and "Failing row" not in out, out


# ---------------------------------------------------------------------------
# Re-test follow-ups: every date a caller gives a dated write is bounded
# ---------------------------------------------------------------------------


def test_the_other_dated_writes_refuse_a_date_outside_1900_to_2100(db_session: Session) -> None:
    """Reconcile ``as_of``, a valuation's ``as_of``, a close's dates, a
    schedule's ``dtstart`` (create and edit) and a statement's date: the
    same words as a transaction's date. ``POST /accounts/{id}/reconcile``
    with ``as_of`` 0001-01-01 answered 200 and stored a row dated that day."""
    from purser import networth, reconciliation, schedules
    from purser.ledger import LedgerError
    from purser.ledger.lifecycle import close_account
    from tests.test_feed_plaid_history import make_token

    token = make_token(db_session)
    chk = ledger.create_account(
        db_session, name="Bound Chk", type_="checking", path="assets.bound_chk", actor_token_id=None
    )
    loan = ledger.create_account(
        db_session,
        name="Bound Loan",
        type_="loan",
        path="liabilities.bound_loan",
        actor_token_id=None,
    )
    category = ledger.ensure_category_path(db_session, "expenses.bound", actor_token_id=None)
    db_session.commit()
    year_one = date(1, 1, 1)
    refusals = {
        "as_of": lambda: reconciliation.reconcile(
            db_session,
            account_id=chk.id,
            as_of=year_one,
            statement_balance=Decimal("0"),
            token=token,
        ),
        "valuation": lambda: networth.record_valuation(
            db_session,
            account_ref=str(loan.id),
            as_of=date(2101, 1, 1),
            value=Decimal("-1000"),
            actor_token_id=None,
        ),
        "closed_on": lambda: close_account(
            db_session, account_id=chk.id, adjustment_category=None, token=token, closed_on=year_one
        ),
        "dtstart": lambda: schedules.create_schedule(
            db_session,
            account_ref=str(chk.id),
            rrule="FREQ=MONTHLY",
            amount_type="fixed",
            amount=Decimal("-5"),
            token=token,
            category_path=str(category.path),
            payee_name="Bound Payee",
            dtstart=year_one,
        ),
        "statement_date": lambda: schedules.record_statement_balance(
            db_session,
            token=token,
            statement_balance=Decimal("10"),
            statement_date=year_one,
            transaction_id=uuid.uuid4(),
        ),
    }
    for label, call in refusals.items():
        with pytest.raises(LedgerError, match="must be between 1900-01-01 and 2100-12-31") as exc:
            call()
        db_session.rollback()
        assert "got 0001-01-01" in str(exc.value) or "got 2101-01-01" in str(exc.value), label
    made = schedules.create_schedule(
        db_session,
        account_ref=str(chk.id),
        rrule="FREQ=MONTHLY",
        amount_type="fixed",
        amount=Decimal("-5"),
        token=token,
        category_path=str(category.path),
        payee_name="Bound Payee",
        dtstart=today(),
    )
    db_session.commit()
    schedule_id = made.id if hasattr(made, "id") else made["id"]
    with pytest.raises(LedgerError, match="dtstart must be between"):
        schedules.update_schedule(
            db_session, schedule_id=schedule_id, token=token, dtstart=date(9999, 12, 31)
        )
    db_session.rollback()


def test_reconcile_over_rest_refuses_year_1(admin_client: Any, db_session: Session) -> None:
    ledger.create_account(
        db_session, name="Rec Chk", type_="checking", path="assets.rec_chk", actor_token_id=None
    )
    db_session.commit()
    account_id = db_session.execute(
        text("SELECT id FROM accounts WHERE path = 'assets.rec_chk'")
    ).scalar_one()
    token = admin_client.post("/tokens", json={"name": "writer", "scopes": ["read", "write"]})
    auth = {"Authorization": f"Bearer {token.json()['token']}"}
    r = admin_client.post(
        f"/accounts/{account_id}/reconcile",
        json={"as_of": "0001-01-01", "statement_balance": "0"},
        headers=auth,
    )
    assert r.status_code == 422 and "as_of must be between 1900-01-01" in r.text, r.text


# ---------------------------------------------------------------------------
# Re-test follow-ups: a history that keeps failing reads pending, then asks
# a person
# ---------------------------------------------------------------------------


def _unreadable_page(plaid: fake.FakePlaid) -> None:
    plaid.answer(
        "/investments/transactions/get",
        {**fake.history_body([div("a", 40, "-100")]), "total_investment_transactions": "x"},
    )


def test_a_backed_off_history_reads_pending_past_the_first_week(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """DESIGN §7.7: "the link reads history_pending meanwhile". Past the
    full-pull week, the sync inside the back-off said ``false``."""
    from purser.feed import inventory
    from tests.test_feed_plaid_history_fixes import past_full_pull

    connection, _ira, _k = linked(db_session)
    sync(db_session, connection)  # a whole answer: nothing pending but the week
    past_full_pull(db_session, connection)
    _unreadable_page(plaid)
    assert sync(db_session, connection)["investment_history"]["status"] == "failed"
    r = sync(db_session, connection)  # inside the back-off: no history asked
    assert r.get("history_pending") is True, r
    login = next(
        lg for lg in inventory.feed_status(db_session)["logins"] if lg["provider"] == "plaid"
    )
    assert login["history_pending"] is True


def test_a_history_that_fails_three_times_in_a_row_asks_a_person(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """A lasting failure backs off to about once a week and the link reads
    healthy in between: after three answers in a row that were not whole or
    could not be imported, Needs attention lists the link (``check_history``)
    until a whole answer comes."""
    from purser import attention
    from purser.feed import inventory

    connection, _ira, _k = linked(db_session)
    _unreadable_page(plaid)
    item = db_session.get(PlaidItem, connection.id)
    assert item is not None

    def bank_items() -> list[dict[str, Any]]:
        groups = {g["key"]: g for g in attention.picture(db_session)["groups"]}
        return list((groups.get("bank_connections") or {}).get("items") or [])

    for attempt in (1, 2, 3):
        item.history_retry_after = None  # the back-off has run out
        db_session.commit()
        sync(db_session, connection)
        assert item.history_partial_count == attempt
        flagged = [i for i in bank_items() if i.get("action") == "check_history"]
        assert bool(flagged) is (attempt == 3), (attempt, flagged)
    login = next(
        lg for lg in inventory.feed_status(db_session)["logins"] if lg["provider"] == "plaid"
    )
    assert login["action"] == "check_history"
    from purser.feed import health

    (problem,) = [p for p in health.login_problems(db_session) if p["code"] == "history.attention"]
    assert "3 times in a row" in problem["message"], problem
    plaid.history([div("a", 40, "-100")])
    item.history_retry_after = None
    db_session.commit()
    sync(db_session, connection)
    assert item.history_partial_count == 0
    assert not [i for i in bank_items() if i.get("action") == "check_history"]


# ---------------------------------------------------------------------------
# Re-test follow-ups: a file's refused date names its line
# ---------------------------------------------------------------------------


def test_a_refused_file_date_names_its_line() -> None:
    from purser.core import csv_import, qif

    qif_text = "!Type:Bank\nD01/02/2024\nT-5.00\nPA\n^\nD01/01/2150\nT-6.00\nPB\n^\n"
    with pytest.raises(qif.QifParseError, match=r"^line 6: QIF date '01/01/2150' is outside"):
        qif.parse(qif_text)
    with pytest.raises(qif.QifParseError, match=r"^line 2: "):
        qif.parse("!Type:Bank\nD13/45/2024\nT-5.00\n^\n")
    header = "Date,Amount,Description\n"
    with pytest.raises(
        csv_import.CsvParseError, match=r"^CSV line 3: date '1/1/2150' is outside 1900 to 2100$"
    ):
        csv_import.parse_csv(header + "2024-01-02,-5.00,A\n1/1/2150,-6.00,B\n")
    with pytest.raises(
        csv_import.CsvParseError, match=r"^CSV line 2: date '0001-01-01' is outside"
    ):
        csv_import.parse_csv(header + "0001-01-01,-5.00,A\n")
    with pytest.raises(csv_import.CsvParseError) as exc:
        csv_import.parse_csv(header + "2024-01-02,-5.00,A\n\n31/31/2024,-6.00,B\n")
    assert str(exc.value) == "CSV line 4: unparseable date: '31/31/2024'"
    assert "QIF" not in str(exc.value)
