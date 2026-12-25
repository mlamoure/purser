"""The lot CSV import (issue #625, decision 367): a broker's file of open
and closed lots becomes the capture an agent would send. Synthetic files
only (made-up symbols, dates and amounts; no broker's own layout)."""

import uuid
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from purser import db
from purser.core import lot_csv
from purser.holdings import captures, lot_import, lots, service
from purser.ledger import LedgerError
from purser.models import HoldingsCapture, Lot, LotDisposition, PositionEvent, RawFetch
from tests.conftest import now, today
from tests.test_lots_feed import D, _account, _feed, _symbol


def _iso(days: int) -> str:
    return (today() - days * D).isoformat()


def _us(days: int) -> str:
    day = today() - days * D
    return f"{day.month:02d}/{day.day:02d}/{day.year}"


def _unrealized(symbol: str) -> str:
    return (
        "Symbol,Date Acquired,Quantity,Cost Per Share,Total Cost,Market Value,Gain/Loss\n"
        f'{symbol},{_us(700)},60.000,$8.00,"$480.00","$600.00",$120.00\n'
        f'{symbol},{_us(200)},40.000,$9.00,"$360.00","$400.00",$40.00\n'
    )


def _realized(symbol: str) -> str:
    return (
        "Symbol,Date Acquired,Date Sold,Quantity,Proceeds,Cost Basis,Short/Long,"
        "Wash Sale Loss Disallowed\n"
        f'{symbol},{_iso(900)},{_iso(50)},5,"$100.00",$50.00,Long,\n'
        f"{symbol},{_iso(120)},{_iso(60)},2,$30.00,(40.00),Short,$10.00\n"
    )


def _import(session: Session, account, content: str, **options):  # type: ignore[no-untyped-def]
    # The fixtures' slashed dates are month first; a test of the format read
    # from the file sends date_format=None.
    options.setdefault("date_format", "mdy")
    data = lot_import.ImportIn(account=str(account.id), content=content, **options)
    planned = lot_import.preview(session, data)
    if planned.conflicts:
        return planned, None
    applied = lot_import.commit(session, data, expect_hash=planned.plan_hash, token=None)
    return planned, applied


def _counts(session: Session) -> tuple[int, ...]:
    return tuple(
        session.execute(select(func.count()).select_from(model)).scalar_one()
        for model in (HoldingsCapture, RawFetch, Lot, LotDisposition, PositionEvent)
    )


class TestLayouts:
    def test_an_unrealized_lot_file_loads_its_lots(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        planned, applied = _import(db_session, account, _unrealized(symbol))
        assert applied is not None and not planned.conflicts
        position = service.open_position(db_session, account.id, symbol)
        lots = list(db_session.execute(select(Lot).where(Lot.position_id == position.id)).scalars())
        assert sorted(lot.cost_basis for lot in lots) == [Decimal(360), Decimal(480)]
        raw = db_session.get(RawFetch, applied.capture.raw_fetch_id)
        assert raw is not None and raw.source == "lot_csv"

    def test_a_realized_file_records_closed_lots_with_their_wash_sale(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _planned, applied = _import(db_session, account, _realized(symbol))
        assert applied is not None
        rows = list(db_session.execute(select(LotDisposition)).scalars())
        mine = [r for r in rows if r.capture_id == applied.capture.id]
        assert {(r.term, r.wash_sale_adjustment) for r in mine} == {
            ("long", None),
            ("short", Decimal("10.0000")),
        }
        assert applied.capture.completeness == "partial"

    def test_a_file_of_one_holding_takes_its_symbol(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "60"})
        content = f"Acquired,Shares,Cost Basis\n{_iso(700)},60,480\n"
        with pytest.raises(LedgerError, match="symbol"):
            _import(db_session, account, content)
        _planned, applied = _import(db_session, account, content, symbol=symbol)
        assert applied is not None

    def test_a_column_map_names_unusual_headers(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "60"})
        content = f"Ticker Code,Bought,Units Held,Paid\n{symbol},{_us(700)},60,480\n"
        _planned, applied = _import(
            db_session,
            account,
            content,
            column_map={
                "symbol": "Ticker Code",
                "acquired_on": "Bought",
                "quantity": "Units Held",
                "cost_basis": "Paid",
            },
        )
        assert applied is not None

    def test_day_first_dates(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "60"})
        day = today() - 700 * D
        dmy = f"{day.day:02d}/{day.month:02d}/{day.year}"
        content = f"Symbol,Date Acquired,Quantity,Total Cost\n{symbol},{dmy},60,480\n"
        _import(db_session, account, content, date_format="dmy")
        lot = db_session.execute(select(Lot).order_by(Lot.created_at.desc()).limit(1)).scalar_one()
        assert lot.acquired_on == day


class TestHeaders:
    def test_price_per_share_and_source_need_a_column_map(self) -> None:
        """On an unrealized file "Price Per Share" is usually today's price,
        and "Source" would become the plan, part of a lot's identity."""
        content = (
            "Symbol,Date Acquired,Quantity,Total Cost,Price Per Share,Source\n"
            "SYNA,2021-03-04,5,40,12.50,Synthetic Feed\n"
        )
        [line] = lot_csv.parse(content)
        assert line.basis_per_share is None and line.plan is None
        [mapped] = lot_csv.parse(
            content, column_map={**_BASE_MAP, "basis_per_share": "Price Per Share"}
        )
        assert mapped.basis_per_share == Decimal("12.50")

    @pytest.mark.parametrize(
        ("cell", "value"),
        [
            ("€480.00", "480.00"),
            ("£1,480.00", "1480.00"),
            ("USD 480.00", "480.00"),
            ("480.00 EUR", "480.00"),
            ("(€40.00)", "-40.00"),
            ("-£40.00", "-40.00"),
        ],
    )
    def test_amounts_may_carry_a_currency_sign_or_code(self, cell: str, value: str) -> None:
        content = (
            "Symbol,Date Acquired,Date Sold,Quantity,Proceeds\n"
            f'SYNA,2021-03-04,2022-03-04,5,"{cell}"\n'
        )
        [line] = lot_csv.parse(content)
        assert line.proceeds == Decimal(value)

    def test_of_two_columns_for_one_field_the_more_specific_name_is_read(self) -> None:
        content = (
            "Symbol,Date Acquired,Quantity,Cost Basis,Adjusted Cost Basis\n"
            "SYNA,2021-03-04,5,40.00,45.00\n"
        )
        [line] = lot_csv.parse(content)
        assert line.cost_basis == Decimal("45.00")

    def test_two_columns_of_one_name_ask_which_one(self) -> None:
        """Columns not found, naming the field, so the mapping opens with the
        other columns as found; a map naming that field settles it."""
        content = "Symbol,Date Acquired,Quantity,Quantity\nSYNA,2021-03-04,5,6\n"
        with pytest.raises(lot_csv.LotCsvError, match="2 columns are named 'Quantity'") as caught:
            lot_csv.parse(content)
        assert caught.value.missing == ("quantity",)
        assert caught.value.headers == ("Symbol", "Date Acquired", "Quantity", "Quantity")
        assert caught.value.detected == {"symbol": "Symbol", "acquired_on": "Date Acquired"}

    def test_a_column_map_lays_over_the_columns_found(self) -> None:
        """E2 review blocker: a map for the columns not recognized keeps the
        sale columns found by name, so a sale row stays a closed lot."""
        content = (
            "Fund,Bought,Held,Date Sold,Proceeds,Wash Sale\n"
            "SYNA,2021-03-04,5,2022-03-04,60.00,4.00\n"
        )
        with pytest.raises(lot_csv.LotCsvError) as caught:
            lot_csv.parse(content)
        assert caught.value.missing == ("symbol", "acquired_on", "quantity")
        assert caught.value.detected == {
            "sold_on": "Date Sold",
            "proceeds": "Proceeds",
            "wash_sale_adjustment": "Wash Sale",
        }
        [line] = lot_csv.parse(
            content, column_map={"symbol": "Fund", "acquired_on": "Bought", "quantity": "Held"}
        )
        assert line.sold_on is not None and line.sold_on.isoformat() == "2022-03-04"
        assert (line.proceeds, line.wash_sale_adjustment) == (Decimal("60.00"), Decimal("4.00"))

    def test_a_column_map_wins_for_the_fields_it_names(self) -> None:
        content = "Symbol,Date Acquired,Quantity,Units\nSYNA,2021-03-04,5,6\n"
        [line] = lot_csv.parse(content, column_map={"quantity": "Units"})
        assert line.quantity == Decimal("6") and line.symbol == "SYNA"


_BASE_MAP = {"symbol": "Symbol", "acquired_on": "Date Acquired", "quantity": "Quantity"}


class TestDateFormat:
    """With no ``date_format`` the order of slashed dates is read from the
    file: a first part above 12 is day first, a second part above 12 month
    first; a file that settles nothing is asked for it."""

    HEAD = "Symbol,Date Acquired,Date Sold,Quantity,Total Cost,Proceeds\n"

    def test_a_day_above_12_first_reads_the_file_day_first(self) -> None:
        lines = lot_csv.parse(self.HEAD + "SYNA,03/04/2021,,5,40,\nSYNA,25/03/2021,,5,40,\n")
        assert [line.acquired_on.isoformat() for line in lines] == ["2021-04-03", "2021-03-25"]

    def test_a_day_above_12_second_reads_the_file_month_first(self) -> None:
        lines = lot_csv.parse(self.HEAD + "SYNA,03/04/2021,12/25/2022,5,40,60\n")
        assert lines[0].acquired_on.isoformat() == "2021-03-04"
        assert lines[0].sold_on is not None and lines[0].sold_on.isoformat() == "2022-12-25"

    def test_a_file_that_settles_nothing_asks_for_date_format(self) -> None:
        with pytest.raises(lot_csv.DateOrderUnknown, match="day or the month"):
            lot_csv.parse(self.HEAD + "SYNA,03/04/2021,,5,40,\n")
        lines = lot_csv.parse(self.HEAD + "SYNA,03/04/2021,,5,40,\n", date_format="dmy")
        assert lines[0].acquired_on.isoformat() == "2021-04-03"

    def test_day_month_name_year_dates_read_in_any_case(self) -> None:
        lines = lot_csv.parse(self.HEAD + "SYNA,04-Mar-2021,25-DEC-2022,5,40,60\n")
        assert lines[0].acquired_on.isoformat() == "2021-03-04"
        assert lines[0].sold_on is not None and lines[0].sold_on.isoformat() == "2022-12-25"
        with pytest.raises(lot_csv.LotCsvError, match="row 1, column 'Date Acquired'"):
            lot_csv.parse(self.HEAD + "SYNA,04-Mzr-2021,,5,40,\n")

    def test_a_file_of_iso_dates_needs_no_format(self) -> None:
        lines = lot_csv.parse(self.HEAD + "SYNA,2021-03-04,,5,40,\n")
        assert lines[0].acquired_on.isoformat() == "2021-03-04"

    def test_over_rest_an_unsettled_file_is_a_422(self, admin_client) -> None:  # type: ignore[no-untyped-def]
        with db.get_sessionmaker()() as session:
            account = _account(session)
            session.commit()
            account_id = str(account.id)
        bad = admin_client.post(
            f"/accounts/{account_id}/lot-imports",
            json={"content": self.HEAD + "SYNA,03/04/2021,,5,40,\n"},
        )
        assert bad.status_code == 422, bad.text
        assert bad.json()["detail"]["code"] == "date_order_unknown"


class TestRefusals:
    def test_a_row_with_no_acquisition_date_is_named(self, db_session: Session) -> None:
        account = _account(db_session)
        content = "Symbol,Date Acquired,Quantity,Total Cost\nSYNA,Various,10,80\n"
        with pytest.raises(LedgerError, match=r"row 1, column 'Date Acquired'"):
            _import(db_session, account, content)
        blank = "Symbol,Date Acquired,Quantity,Total Cost\nSYNA,,10,80\n"
        with pytest.raises(LedgerError, match=r"row 1, column 'Date Acquired'"):
            _import(db_session, account, blank)

    def test_a_cell_that_cannot_be_read_names_row_and_column(self, db_session: Session) -> None:
        account = _account(db_session)
        content = (
            "Symbol,Date Acquired,Quantity,Total Cost\n"
            f"SYNA,{_iso(400)},10,80\nSYNA,{_iso(300)},ten,80\n"
        )
        with pytest.raises(LedgerError, match=r"row 2, column 'Quantity'"):
            _import(db_session, account, content)

    def test_a_symbol_that_is_no_ticker_names_its_row(self, db_session: Session) -> None:
        account = _account(db_session)
        content = (
            "Symbol,Date Acquired,Quantity,Total Cost\n"
            f"SYNA,{_iso(400)},10,80\nCASH & SWEEP,{_iso(300)},10,80\n"
        )
        with pytest.raises(LedgerError, match=r"row 2, column 'Symbol': symbol 'CASH & SWEEP'"):
            _import(db_session, account, content)

    def test_a_file_of_too_many_symbols_is_asked_to_be_split(self, db_session: Session) -> None:
        account = _account(db_session)
        rows = "".join(f"S{n:04d},{_iso(400)},1,8\n" for n in range(201))
        with pytest.raises(LedgerError, match="split the file"):
            _import(db_session, account, "Symbol,Date Acquired,Quantity,Total Cost\n" + rows)

    @pytest.mark.parametrize("cell", ["Infinity", "-Infinity", "NaN", "sNaN"])
    def test_a_number_that_is_not_finite_names_row_and_column(
        self, db_session: Session, cell: str
    ) -> None:
        account = _account(db_session)
        content = f"Symbol,Date Acquired,Quantity,Total Cost\nSYNA,{_iso(400)},10,{cell}\n"
        with pytest.raises(LedgerError, match=r"row 1, column 'Total Cost'"):
            _import(db_session, account, content)


class TestCapture:
    def test_the_preview_is_the_commit_and_a_complete_file_flags_missing_lots(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        planned, applied = _import(db_session, account, _unrealized(symbol))
        assert applied is not None and applied.preview.plan_hash == planned.plan_hash
        only_one = f"Symbol,Date Acquired,Quantity,Total Cost\n{symbol},{_us(700)},60,480\n"
        missing, _ = _import(db_session, account, only_one)
        assert {c.code for s in missing.symbols for c in s.plan.conflicts} == {
            "missing_from_capture"
        }

    def test_the_same_file_again_on_another_day_writes_nothing(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _import(db_session, account, _unrealized(symbol), as_of=today() - 5 * D)
        before = _counts(db_session)
        planned, applied = _import(db_session, account, _unrealized(symbol), as_of=today())
        assert planned.already_applied is not None and applied is not None and applied.retry
        assert _counts(db_session) == before

    def test_a_voided_lot_comes_back_with_a_new_capture_not_the_same_file(
        self, db_session: Session
    ) -> None:
        """#1609, as designed: the file is its own retry key, so importing it
        again after voiding a lot it recorded writes nothing. The remedy is
        the same list as a new capture (a new ``captured_at``)."""
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        planned, applied = _import(db_session, account, _unrealized(symbol))
        assert applied is not None
        wrong = applied.created_lots[0]
        lots.void_lot(db_session, lot_id=wrong, note=None, token=None)
        before = _counts(db_session)
        _, again = _import(db_session, account, _unrealized(symbol))
        assert again is not None and again.retry and again.capture.id == applied.capture.id
        assert _counts(db_session) == before

        later = planned.capture.captured_at + timedelta(minutes=1)
        fresh = replace(planned.capture, captured_at=later)
        plan = captures.preview(db_session, fresh, now=later)
        assert plan.already_applied is None and not plan.conflicts
        recorded = captures.commit(
            db_session, fresh, expect_hash=plan.plan_hash, token=None, now=later
        )
        assert not recorded.retry
        (lot_id,) = recorded.created_lots
        voided, lot = db_session.get_one(Lot, wrong), db_session.get_one(Lot, lot_id)
        assert voided.voided_at is not None and lot.voided_at is None
        assert (lot.acquired_on, lot.quantity) == (voided.acquired_on, voided.quantity)

    def test_the_same_file_saved_with_a_bom_and_crlf_is_a_retry(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _import(db_session, account, _unrealized(symbol))
        before = _counts(db_session)
        resaved = "\ufeff" + _unrealized(symbol).replace("\n", "\r\n")
        planned, applied = _import(db_session, account, resaved)
        assert planned.already_applied is not None and applied is not None and applied.retry
        assert _counts(db_session) == before

    def test_a_lot_alone_on_its_day_is_an_agents_lot(self, db_session: Session) -> None:
        """Only lots that share a day and plan are numbered, so the same lot
        sent by an agent afterwards (no ordinal) is a repeat of the file."""
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        content = (
            "Symbol,Date Acquired,Quantity,Total Cost\n"
            f"{symbol},{_iso(700)},50,400\n{symbol},{_iso(500)},30,240\n"
            f"{symbol},{_iso(500)},20,160\n"
        )
        planned, applied = _import(db_session, account, content)
        assert applied is not None
        [position] = planned.capture.positions
        assert [lot.ordinal for lot in position.lots] == [None, 1, 2]
        agent = captures.LotCaptureIn(
            account=str(account.id),
            as_of=today(),
            captured_at=now(),
            completeness=captures.COMPLETE,
            positions=(
                captures.SymbolIn(
                    symbol=symbol,
                    lots=(
                        captures.LotIn(today() - 700 * D, Decimal(50), cost_basis=Decimal(400)),
                        captures.LotIn(
                            today() - 500 * D, Decimal(30), ordinal=1, cost_basis=Decimal(240)
                        ),
                        captures.LotIn(
                            today() - 500 * D, Decimal(20), ordinal=2, cost_basis=Decimal(160)
                        ),
                    ),
                ),
            ),
        )
        assert captures.preview(db_session, agent).repeat_of == applied.capture.id

    def test_a_file_committed_with_skipped_symbols_plans_again(self, db_session: Session) -> None:
        """A commit that skipped a symbol is not the file's answer: the same
        file imported again plans again, so the skipped symbol can apply."""
        account = _account(db_session)
        fits, over = _symbol(), _symbol()
        _feed(db_session, account, today() - 10 * D, {fits: "100", over: "50"})
        content = (
            "Symbol,Date Acquired,Quantity,Total Cost\n"
            f"{fits},{_iso(700)},100,800\n{over},{_iso(600)},60,480\n"
        )
        data = lot_import.ImportIn(account=str(account.id), content=content)
        planned = lot_import.preview(db_session, data)
        assert planned.conflicts
        first = lot_import.commit(
            db_session, data, expect_hash=planned.plan_hash, skip_conflicts=True, token=None
        )
        assert first.skipped_symbols == (over,)
        _feed(db_session, account, today() - 2 * D, {fits: "100", over: "60"})
        again = lot_import.preview(db_session, data)
        assert again.already_applied is None and not again.conflicts
        second = lot_import.commit(db_session, data, expect_hash=again.plan_hash, token=None)
        assert not second.retry and second.skipped_symbols == ()
        assert service.open_position(db_session, account.id, over) is not None
        # Applied in full, the file is answered as a retry from now on.
        assert lot_import.preview(db_session, data).already_applied == second.capture


def test_lot_imports_over_rest(admin_client) -> None:  # type: ignore[no-untyped-def]
    with db.get_sessionmaker()() as session:
        account = _account(session)
        symbol = _symbol()
        _feed(session, account, today() - 10 * D, {symbol: "100"})
        session.commit()
        account_id = str(account.id)
    body = {"content": _unrealized(symbol), "date_format": "mdy"}
    preview = admin_client.post(f"/accounts/{account_id}/lot-imports", json=body)
    assert preview.status_code == 200, preview.text
    done = admin_client.post(
        f"/accounts/{account_id}/lot-imports",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert done.status_code == 200 and done.json()["applied"], done.text
    again = admin_client.post(
        f"/accounts/{account_id}/lot-imports",
        json={**body, "dry_run": False, "expect_hash": "any", "as_of": _iso(1)},
    )
    assert again.status_code == 200 and again.json()["retry"], again.text
    # A retry ignores a new as-of: the answer is the first capture's.
    assert done.json()["as_of"] == today().isoformat()
    assert again.json()["as_of"] == today().isoformat()
    retry_preview = admin_client.post(
        f"/accounts/{account_id}/lot-imports", json={**body, "as_of": _iso(1)}
    )
    assert retry_preview.json()["retry"] and retry_preview.json()["as_of"] == today().isoformat()
    bad = admin_client.post(
        f"/accounts/{account_id}/lot-imports", json={"content": "Symbol,Quantity\nX,1\n"}
    )
    assert (bad.status_code == 422 and "Date" in bad.text) or "acquired_on" in bad.text
    infinite = admin_client.post(
        f"/accounts/{account_id}/lot-imports",
        json={"content": f"Symbol,Date Acquired,Quantity\n{symbol},{_iso(400)},sNaN\n"},
    )
    assert infinite.status_code == 422 and "row 1, column 'Quantity'" in infinite.text


def test_unreadable_files_answer_where_over_rest(admin_client) -> None:  # type: ignore[no-untyped-def]
    """A 422 a screen can act on (E2): the fields no column was found for
    with the file's own headers (to map them), or the row and column of a
    cell that cannot be read."""
    with db.get_sessionmaker()() as session:
        account = _account(session)
        session.commit()
        url = f"/accounts/{account.id}/lot-imports"
    unknown = admin_client.post(url, json={"content": "Fund,Bought,Units\nX,2026-01-02,1\n"})
    assert unknown.status_code == 422, unknown.text
    detail = unknown.json()["detail"]
    assert detail["code"] == "columns_not_found"
    assert detail["missing"] == ["symbol", "acquired_on"]
    assert detail["columns"] == ["Fund", "Bought", "Units"]
    assert detail["row"] is None and "Fund" in detail["message"]
    one_holding = admin_client.post(url, json={"content": "Date Acquired,Quantity\n2026-01-02,1\n"})
    assert one_holding.json()["detail"]["missing"] == ["symbol"]
    lacks = admin_client.post(
        url,
        json={"content": "Fund,Bought,Units\nX,2026-01-02,1\n", "column_map": {"symbol": "Ticker"}},
    )
    assert lacks.json()["detail"]["code"] == "columns_not_found"
    assert lacks.json()["detail"]["columns"] == ["Fund", "Bought", "Units"]
    cell = admin_client.post(
        url,
        json={"content": "Symbol,Date Acquired,Quantity\nX,2026-01-02,1\nX,someday,2\n"},
    )
    assert cell.status_code == 422, cell.text
    detail = cell.json()["detail"]
    assert detail["code"] == "unreadable_file"
    assert (detail["row"], detail["column"]) == (2, "Date Acquired")
    assert detail["missing"] == [] and detail["columns"] == [] and detail["detected"] == {}
    found = admin_client.post(
        url, json={"content": "Fund,Bought,Units,Date Sold\nX,2026-01-02,1,2026-02-02\n"}
    )
    assert found.json()["detail"]["detected"] == {"quantity": "Units", "sold_on": "Date Sold"}
    twice = admin_client.post(
        url, json={"content": "Symbol,Date Acquired,Quantity,Quantity\nX,2026-01-02,1,2\n"}
    )
    detail = twice.json()["detail"]
    assert (detail["code"], detail["missing"]) == ("columns_not_found", ["quantity"])
    assert detail["detected"] == {"symbol": "Symbol", "acquired_on": "Date Acquired"}


_SETTINGS = settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@_SETTINGS
@given(
    st.lists(
        st.tuples(st.integers(30, 900), st.integers(1, 40), st.booleans()),
        min_size=1,
        max_size=6,
    ),
    st.integers(0, 20),
)
def test_reimporting_a_file_creates_no_rows(
    migrated_engine: Engine, rows: list[tuple[int, int, bool]], later: int
) -> None:
    """Guardrail 3: any file imported again, with any as-of, writes nothing."""
    note(repr(rows))
    with db.get_sessionmaker()() as session:
        account = _account(session)
        symbol = f"R{uuid.uuid4().hex[:7].upper()}"
        total = sum(q for _a, q, closed in rows if not closed)
        _feed(session, account, today() - 40 * D, {symbol: str(total or 1)})
        lines = ["Symbol,Date Acquired,Date Sold,Quantity,Total Cost,Proceeds"]
        for n, (age, quantity, closed) in enumerate(rows):
            sold = _iso(35 + n) if closed else ""
            proceeds = f"{quantity * 12}.00" if closed else ""
            lines.append(
                f"{symbol},{_iso(age + 40)},{sold},{quantity},{quantity * 8}.00,{proceeds}"
            )
        content = "\n".join(lines) + "\n"
        try:
            _planned, applied = _import(session, account, content, as_of=today() - 30 * D)
        except LedgerError:
            session.rollback()
            return
        if applied is None:
            session.rollback()
            return
        before = _counts(session)
        _again, second = _import(session, account, content, as_of=today() - timedelta(days=later))
        assert second is not None and second.retry
        assert _counts(session) == before
        session.rollback()
