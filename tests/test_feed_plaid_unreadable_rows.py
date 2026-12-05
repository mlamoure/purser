# ruff: noqa: F811  (the plaid fixture, re-exported from the sibling module)
"""The dates no ledger row may carry, and database errors in logs (#1013, the
2026.12.0 security review of #688 slice 2: L2 to L4).

L2: the date arithmetic on ledger dates cannot overflow, and a person's or
an agent's row takes a date between 1900 and 2100 only. L3: a database
error's text never holds its bound values. L4: no symbol carries Plaid's
security id. (L1's checks of Plaid's answers were removed with #688's
connector trims, decision 192: an answer Purser cannot store fails the
sync like any other error.)

No test reaches Plaid (``tests/plaid_fake.py``); every figure is synthetic."""

import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import ledger, starting_balance
from purser.core import ledger as core
from purser.feed.providers import plaid as plaid_provider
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


def _with(row: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {**row, **fields}


def _ira(body: dict[str, Any]) -> dict[str, Any]:
    return next(a for a in body["accounts"] if a["account_id"] == "acct-ira")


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
    """A row dated 0001-01-01 on an account whose starting balance was set
    on the broker's figure (one a database can hold from before the dates
    were bounded): the starting balance's arithmetic (the day before the
    earliest row) is clamped and the sync succeeds."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    plaid.history([div("a", 40, "-100")])
    sync(db_session, connection)
    opening = starting_balance.get(db_session, ira.id)
    assert opening is not None and opening.reported == Decimal("10.0000")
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


# ---------------------------------------------------------------------------
# Re-test follow-ups: every date a caller gives a dated write is bounded
# ---------------------------------------------------------------------------


def test_the_other_dated_writes_refuse_a_date_outside_1900_to_2100(db_session: Session) -> None:
    """Reconcile ``as_of`` (a loan's too), a close's dates, a
    schedule's ``dtstart`` (create and edit) and a statement's date: the
    same words as a transaction's date. ``POST /accounts/{id}/reconcile``
    with ``as_of`` 0001-01-01 answered 200 and stored a row dated that day."""
    from purser import reconciliation, schedules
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
        "loan_as_of": lambda: reconciliation.reconcile(
            db_session,
            account_id=loan.id,
            as_of=year_one,
            statement_balance=Decimal("1000"),
            token=token,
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
