"""The Quicken for Mac investment reader (issue #811): share counts over
time, splits, closes and cash, from a synthetic Core Data-shaped SQLite file
(``tests/quicken_investment_store.py``). No database: the reader is pure.

Property (hypothesis): for any sequence of share-moving rows and splits, the
derived count on every day equals an exact rational running computation
rounded to six places.
"""

import json
import plistlib
import sqlite3
import time
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from purser.core import quicken_mac_investments as quicken
from tests import quicken_investment_store as store
from tests.test_quicken_mac import (
    DISGUISES,
    chained_view,
    disguise,
    index_on_catalog,
    read_in_child,
)

D = Decimal
DAY = date(2024, 1, 10)


def _file(tmp_path: Path) -> store.InvestmentStore:
    return store.InvestmentStore(tmp_path / "data")


def test_share_counts_on_every_day_the_count_changed(tmp_path: Path) -> None:
    """Buys, a sell, a reinvested dividend, a split and shares transferred
    in: the count at the end of each day, and the file's lots agree."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10", amount="-1000")
    file.add_action(account, fund, date(2024, 2, 14), store.BUY, units="5.5", amount="-605")
    file.add_action(account, fund, date(2024, 3, 20), store.SELL, units="-3.25", amount="390")
    file.add_action(account, fund, date(2024, 4, 15), store.REINVEST_DIVIDEND, units="0.123456")
    file.add_action(account, fund, date(2024, 6, 3), 0, ratio=("2", "1"))
    file.add_action(account, fund, date(2024, 7, 8), store.ADD_SHARES, units="4")
    source = quicken.read(file.close())

    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [(h.on, h.quantity, h.split) for h in position.holdings()] == [
        (DAY, D("10.000000"), None),
        (date(2024, 2, 14), D("15.500000"), None),
        (date(2024, 3, 20), D("12.250000"), None),
        (date(2024, 4, 15), D("12.373456"), None),
        (date(2024, 6, 3), D("24.746912"), Fraction(2)),
        (date(2024, 7, 8), D("28.746912"), None),
    ]
    assert position.lots_agree() is True
    assert quicken.quantity_on(position.holdings(), date(2024, 5, 1)) == D("12.373456")
    assert quicken.quantity_on(position.holdings(), date(2023, 12, 31)) == 0
    assert source.stats["share_rows"] == 5 and source.stats["split_rows"] == 1
    assert [a.name for a in source.accounts] == ["Brokerage One"]
    assert source.securities["EXAMPLE FUND A"].ticker == "EXA"


def test_floats_from_decimal_columns_never_reach_the_arithmetic(tmp_path: Path) -> None:
    """SQLite hands a DECIMAL column back as a float. 0.1 + 0.2 is 0.3 here,
    a close keeps its digits, and cash is cents."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="0.1", amount="-1.10")
    file.add_action(account, fund, DAY, store.BUY, units="0.2", amount="-2.20")
    file.add_quote(fund, DAY, "11.123456")
    file.add_quote(fund, DAY + timedelta(days=1), "12")
    path = file.close()
    # The file does hold floats, as a real one does.
    raw = sqlite3.connect(path).execute("SELECT ZUNITS FROM ZTRANSACTION").fetchall()
    assert all(isinstance(value, float) for (value,) in raw)

    source = quicken.read(path)
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [h.quantity for h in position.holdings()] == [D("0.300000")]
    assert source.quotes["EXAMPLE FUND A"] == [
        (DAY, D("11.123456")),
        (DAY + timedelta(days=1), D("12.000000")),
    ]
    assert source.cash["Brokerage One"] == [(DAY, D("-3.30"))]
    assert quicken.to_decimal(0.1) == D("0.1")
    assert quicken.to_decimal(float("nan")) is None and quicken.to_decimal(True) is None
    assert quicken.to_shares(0.30000000000000004) == D("0.300000")
    assert quicken.to_cents(None) == D("0.00")


def test_an_income_row_with_units_moves_no_shares(tmp_path: Path) -> None:
    """A cash dividend carries the shares it was paid on: information."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10", amount="-1000")
    file.add_action(
        account, fund, DAY + timedelta(days=30), store.DIVIDEND, units="10", amount="12.50"
    )
    file.add_action(account, None, DAY + timedelta(days=31), store.INTEREST, amount="0.75")
    source = quicken.read(file.close())
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [h.quantity for h in position.holdings()] == [D("10.000000")]
    assert position.lots_agree() is True
    assert source.stats["income_rows"] == 2
    assert quicken_cash(source, "Brokerage One") == D("-986.75")


def quicken_cash(source: quicken.InvestmentFile, account: str) -> Decimal:
    return sum((amount for _day, amount in source.cash[account]), D(0))


def test_an_unknown_action_is_judged_by_the_files_lot_table(tmp_path: Path) -> None:
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10")
    # The lots record this one: it moved shares.
    file.add_action(
        account, fund, DAY + timedelta(days=1), store.UNKNOWN_ACTION, units="2", moves_shares=True
    )
    # And not this one: its units are information.
    file.add_action(
        account, fund, DAY + timedelta(days=2), store.UNKNOWN_ACTION, units="7", moves_shares=False
    )
    source = quicken.read(file.close())
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [h.quantity for h in position.holdings()] == [D("10.000000"), D("12.000000")]
    assert [c.action for c in position.changes] == [quicken.BUY, quicken.OTHER]
    assert position.lots_agree() is True
    assert source.stats["unknown_action_rows"] == 2


def test_lots_that_disagree_are_reported(tmp_path: Path) -> None:
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10")
    file.break_lots(account, fund, "11")
    source = quicken.read(file.close())
    assert source.positions[("Brokerage One", "EXAMPLE FUND A")].lots_agree() is False


def test_a_file_without_lot_tables_has_no_check(tmp_path: Path) -> None:
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10")
    file.add_action(account, fund, DAY, store.UNKNOWN_ACTION, units="3", moves_shares=True)
    path = file.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE ZLOT")
        db.execute("DROP TABLE ZLOTMOD")
    source = quicken.read(path)
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert position.lots_agree() is None
    # With no lot table an unknown action cannot be shown to move shares.
    assert [h.quantity for h in position.holdings()] == [D("10.000000")]


def test_rows_apply_in_file_order_and_a_cancelled_day_is_no_change(tmp_path: Path) -> None:
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10")
    # Entered out of order: the split is first in the file's order that day.
    later = DAY + timedelta(days=5)
    file.add_action(account, fund, later, store.BUY, units="1", order=900)
    file.add_action(account, fund, later, 0, ratio=("1", "0.5"), order=100)
    # A buy and a sell that cancel out: the day is not a change.
    quiet = DAY + timedelta(days=9)
    file.add_action(account, fund, quiet, store.BUY, units="4")
    file.add_action(account, fund, quiet, store.SELL, units="-4")
    # A deleted row is a tombstone.
    file.add_action(account, fund, DAY + timedelta(days=12), store.BUY, units="50", deleted=True)
    source = quicken.read(file.close())
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [(h.on, h.quantity, h.split) for h in position.holdings()] == [
        (DAY, D("10.000000"), None),
        (later, D("21.000000"), Fraction(2)),
    ]
    assert source.stats["deleted_rows"] == 1


def test_a_count_below_zero_is_read_as_the_file_has_it(tmp_path: Path) -> None:
    """Shares removed before the row that added them: the file shows a
    negative count for those days, and so does the reader."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.REMOVE_SHARES, units="-5")
    file.add_action(account, fund, DAY + timedelta(days=3), store.ADD_SHARES, units="5")
    source = quicken.read(file.close())
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [h.quantity for h in position.holdings()] == [D("-5.000000"), D("0.000000")]


def test_shares_added_and_removed_each_day(tmp_path: Path) -> None:
    """Each day's net change from Shares Added and Shares Removed (#1344),
    apart from the day's buys and sells; a day where they cancel is left
    out."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10", amount="-100")
    file.add_action(account, fund, DAY + timedelta(days=1), store.ADD_SHARES, units="4.25")
    file.add_action(account, fund, DAY + timedelta(days=1), store.BUY, units="2", amount="-20")
    file.add_action(account, fund, DAY + timedelta(days=1), store.REMOVE_SHARES, units="-1")
    file.add_action(account, fund, DAY + timedelta(days=2), store.REMOVE_SHARES, units="-3")
    file.add_action(account, fund, DAY + timedelta(days=3), store.ADD_SHARES, units="2")
    file.add_action(account, fund, DAY + timedelta(days=3), store.REMOVE_SHARES, units="-2")
    source = quicken.read(file.close())
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert position.in_kind() == {
        DAY + timedelta(days=1): D("3.25"),
        DAY + timedelta(days=2): D("-3"),
    }


def test_accounts_securities_quotes_and_cash(tmp_path: Path) -> None:
    file = _file(tmp_path)
    open_account = file.add_account("Brokerage One", "BROKERAGENORMAL")
    closed = file.add_account("Old Plan", "DEFERREDCOMPRETIREMENT401K", closed_on=date(2025, 3, 31))
    empty = file.add_account("Brokerage One", "RETIREMENTIRA")  # the same name twice
    checking = file.add_account("Everyday Checking", "CHECKING")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    plan = file.add_security("EXAMPLE PLAN FUND")
    twin = file.add_security("EXAMPLE FUND A", "EXA")  # a second record of the same name
    file.add_action(open_account, fund, DAY, store.BUY, units="1", amount="-100")
    file.add_action(closed, plan, DAY, store.BUY, units="2", amount="-20")
    file.add_cash(open_account, DAY, "250")
    file.add_cash(checking, DAY, "-250")
    file.add_cash(checking, DAY, "999", reminder=True)  # a reminder is not history
    file.add_quote(fund, DAY, "100")
    file.add_quote(fund, DAY + timedelta(days=1), "0")  # not a close
    file.add_quote(plan, DAY, "10.5")
    file.add_quote(twin, DAY, "101")
    source = quicken.read(file.close())

    assert [(a.name, a.quicken_type, a.closed, a.closed_on) for a in source.accounts] == [
        ("Brokerage One", "BROKERAGENORMAL", False, None),
        ("Old Plan", "DEFERREDCOMPRETIREMENT401K", True, date(2025, 3, 31)),
        (f"Brokerage One ({empty})", "RETIREMENTIRA", False, None),
    ]
    assert set(source.securities) == {
        "EXAMPLE FUND A",
        "EXAMPLE PLAN FUND",
        f"EXAMPLE FUND A ({twin})",
    }
    assert source.securities["EXAMPLE PLAN FUND"].ticker is None
    assert source.quotes["EXAMPLE FUND A"] == [(DAY, D("100.000000"))]
    assert source.stats["quotes_skipped"] == 1
    assert source.cash["Brokerage One"] == [(DAY, D("150.00"))]
    assert source.cash["Everyday Checking"] == [(DAY, D("-250.00"))]
    assert quicken.close_on(source.quotes["EXAMPLE FUND A"], DAY - timedelta(days=1)) is None
    assert quicken.close_on(source.quotes["EXAMPLE FUND A"], DAY + timedelta(days=40)) == (
        DAY,
        D("100.000000"),
    )
    assert source.model_version == "ModelBundle 1"


def test_split_ratio() -> None:
    assert quicken.split_ratio(1, 1) is None
    assert quicken.split_ratio(None, 1) is None
    assert quicken.split_ratio(0, 2) is None
    assert quicken.split_ratio(2, 1) == Fraction(2)
    assert quicken.split_ratio(1, 0.5) == Fraction(2)
    assert quicken.split_ratio(1, 10) == Fraction(1, 10)
    assert quicken.split_ratio(3, 2) == Fraction(3, 2)


class TestFilesThatCannotBeUsed:
    def test_not_a_database(self, tmp_path: Path) -> None:
        path = tmp_path / "data"
        path.write_bytes(b"this is not a Quicken file")
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(path)
        assert caught.value.code == "not_a_database"

    def test_missing(self, tmp_path: Path) -> None:
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(tmp_path / "nowhere")
        assert caught.value.code == "not_found"

    def test_another_sqlite_database(self, tmp_path: Path) -> None:
        path = tmp_path / "data"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE notes (body TEXT)")
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(path)
        assert caught.value.code == "not_quicken"

    def test_a_store_without_the_investment_tables(self, tmp_path: Path) -> None:
        path = _file(tmp_path).close()
        with sqlite3.connect(path) as db:
            db.execute("DROP TABLE ZSECURITYQUOTE")
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(path)
        assert caught.value.code == "unsupported_schema"
        assert "ZSECURITYQUOTE" in str(caught.value)

    def test_a_bundle_folder_resolves_to_its_data_file(self, tmp_path: Path) -> None:
        bundle = tmp_path / "Money.quicken"
        bundle.mkdir()
        file = store.InvestmentStore(bundle / "data")
        file.add_account("Brokerage One")
        file.close()
        assert [a.name for a in quicken.read(bundle).accounts] == ["Brokerage One"]

    def test_the_file_is_never_written(self, tmp_path: Path) -> None:
        path = _file(tmp_path).close()
        before = path.read_bytes()
        quicken.read(path)
        assert path.read_bytes() == before


_units = st.decimals(min_value=D("-500"), max_value=D("500"), places=8).filter(lambda u: u != 0)
_ratios = st.tuples(st.integers(min_value=1, max_value=20), st.integers(min_value=1, max_value=20))
_rows = st.lists(
    st.tuples(st.integers(min_value=0, max_value=30), _units | _ratios), min_size=1, max_size=40
)


@settings(max_examples=300, deadline=None)
@given(_rows)
def test_the_count_of_every_day_is_the_exact_running_computation(
    rows: list[tuple[int, Decimal | tuple[int, int]]],
) -> None:
    """Whatever the rows, the count at the end of each day is the exact
    running sum, a split multiplying it (rounded to six places), rounded to ten places where the
    reader rounds: after every row."""
    ordered = sorted(rows, key=lambda row: row[0])  # stable: file order within a day
    changes = []
    for offset, what in ordered:
        day = DAY + timedelta(days=offset)
        if isinstance(what, tuple):
            if what[0] == what[1]:
                continue
            changes.append(
                quicken.ShareChange(day, quicken.SPLIT, D(0), Fraction(what[0], what[1]))
            )
        else:
            changes.append(quicken.ShareChange(day, quicken.BUY, what))
    series = quicken.holdings_over_time(changes)

    expected: dict[date, Decimal] = {}
    running = Fraction(0)
    for change in changes:
        exact = (
            running * change.ratio if change.ratio is not None else running + Fraction(change.units)
        )
        places = 10**6 if change.ratio is not None else 10**10
        running = Fraction(round(exact * places), places)
        expected[change.on] = D(running.numerator) / D(running.denominator)
    for point in series:
        assert point.quantity == expected[point.on]
    # Every day whose count differs from the day before is in the series.
    previous = D(0)
    listed = {point.on for point in series}
    for day in sorted(expected):
        if expected[day] != previous:
            assert day in listed
        previous = expected[day]
    for day in sorted(expected):
        assert quicken.quantity_on(series, day) == expected[day]


def test_cash_lines_of_an_investment_account(tmp_path: Path) -> None:
    """Every line of every row of an investment account, as what it is: the
    cash side of a trade, income (paid or reinvested), another cash row with
    its category path, an opening balance, a transfer with a register
    account or with another investment account. Their sum by day is the
    account's cash."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    other = file.add_account("Brokerage Two", "RETIREMENTIRA")
    checking = file.add_account("Everyday Checking", "CHECKING")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    bank = file.add_category("Bank", store.EXPENSE)
    fees = file.add_category("Fees", store.EXPENSE, parent=bank)
    day = DAY
    file.add_cash(account, day, "100.00", opening=True)
    file.add_transfer(checking, account, day, "2000.00")
    file.add_action(account, fund, day, store.BUY, units="10", amount="-1000.50")
    file.add_action(account, fund, day, store.SELL, units="-1", amount="99.25")
    file.add_action(account, fund, day, store.DIVIDEND, units="9", amount="4.10")
    file.add_action(account, fund, day, store.REINVEST_DIVIDEND, units="0.05", cost_basis="5.55")
    file.add_action(account, fund, day, store.ADD_SHARES, units="1")
    file.add_action(account, None, day, store.INTEREST, amount="0.33")
    file.add_cash(account, day, "-7.00", category=fees, payee="Example Broker")
    file.add_cash(account, day, "-1.00")  # Quicken's own Uncategorized
    file.add_transfer(account, other, day, "300.00", arrives=day + timedelta(days=2))
    file.add_cash(account, day, "999.00", reminder=True)  # a reminder is not history
    source = quicken.read(file.close())

    lines = source.cash_lines["Brokerage One"]
    assert [(line.kind, line.amount, line.category, line.security) for line in lines] == [
        (quicken.OPENING, D("100.00"), None, None),
        (quicken.REGISTER_TRANSFER, D("2000.00"), None, None),
        (quicken.SECURITIES, D("-1000.50"), None, "EXAMPLE FUND A"),
        (quicken.SECURITIES, D("99.25"), None, "EXAMPLE FUND A"),
        (quicken.CASH_INCOME, D("4.10"), "Dividend Income", "EXAMPLE FUND A"),
        (quicken.CASH_INCOME, D("5.55"), "Dividend Income", "EXAMPLE FUND A"),
        (quicken.SECURITIES, D("-5.55"), None, "EXAMPLE FUND A"),
        (quicken.CASH_INCOME, D("0.33"), "Interest Income", None),
        (quicken.CASH_ROW, D("-7.00"), "Bank:Fees", None),
        (quicken.CASH_ROW, D("-1.00"), None, None),
        (quicken.INVESTMENT_TRANSFER, D("-300.00"), None, None),
    ]
    assert [line.reinvested for line in lines if line.kind == quicken.CASH_INCOME] == [
        False,
        True,
        False,
    ]
    transfer = lines[-1]
    assert (transfer.peer, transfer.peer_on) == ("Brokerage Two", day + timedelta(days=2))
    assert lines[1].peer == "Everyday Checking"
    assert lines[8].payee == "Example Broker"
    # The lines add up to the account's cash; a register account keeps its rows' amounts.
    assert source.cash["Brokerage One"] == [(day, sum((line.amount for line in lines), D(0)))]
    assert source.cash["Everyday Checking"] == [(day, D("-2000.00"))]
    received = source.cash_lines["Brokerage Two"]
    assert [(r.kind, r.amount, r.peer, r.on) for r in received] == [
        (quicken.INVESTMENT_TRANSFER, D("300.00"), "Brokerage One", day + timedelta(days=2))
    ]
    assert "Everyday Checking" not in source.cash_lines


def test_a_transfer_that_links_nothing_is_a_cash_row(tmp_path: Path) -> None:
    """A line whose transfer text names no line of the file (left by an old
    import) moved cash all the same: an ordinary cash row."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    row = file.add_cash(account, DAY, "-40.00")
    path = file.close()
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = 'Some Old Account' WHERE ZPARENT = ?",
            (row,),
        )
    (line,) = quicken.read(path).cash_lines["Brokerage One"]
    assert (line.kind, line.amount, line.peer) == (quicken.CASH_ROW, D("-40.00"), None)


def test_downloaded_splits_are_read_and_never_applied(tmp_path: Path) -> None:
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10")
    file.add_split(fund, DAY + timedelta(days=30), ("1", "0.5"))
    file.add_split(fund, DAY + timedelta(days=60), ("1", "1"))  # no split at all
    source = quicken.read(file.close())
    assert source.downloaded_splits == [
        quicken.DownloadedSplit("EXAMPLE FUND A", DAY + timedelta(days=30), Fraction(2))
    ]
    position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
    assert [h.quantity for h in position.holdings()] == [D("10.000000")]


class TestSomeoneElsesFile:
    """The store is a person's file, not Purser's: nothing is created beside
    it, its schema is not trusted, and what looks off is counted."""

    def test_a_write_ahead_log_database_gets_nothing_beside_it(self, tmp_path: Path) -> None:
        file = _file(tmp_path)
        file.db.commit()  # the mode cannot change inside a transaction
        assert file.db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        account = file.add_account("Brokerage One")
        fund = file.add_security("EXAMPLE FUND A", "EXA")
        file.add_action(account, fund, DAY, store.BUY, units="10")
        path = file.close()  # the last connection folds the log into the file
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]

        source = quicken.read(path)
        assert source.notes == set()
        assert source.positions[("Brokerage One", "EXAMPLE FUND A")].lots_agree() is True
        # A plain read-only open would have left data-shm and data-wal here.
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]
        # The same file arriving alone (an upload) may be missing a log.
        assert quicken.read(path, standalone=True).notes == {"wal_standalone"}
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]

    @pytest.mark.parametrize("name", ["ZSECURITYQUOTE", "ZLOT", "ZCASHFLOWTRANSACTIONENTRY"])
    def test_a_view_where_quicken_has_a_table_is_refused(self, tmp_path: Path, name: str) -> None:
        """A view could compute anything, the lot check included."""
        file = _file(tmp_path)
        file.add_account("Brokerage One")
        path = file.close()
        with sqlite3.connect(path) as db:
            db.execute(f"ALTER TABLE {name} RENAME TO HIDDEN")
            db.execute(f"CREATE VIEW {name} AS SELECT * FROM HIDDEN")
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(path)
        assert caught.value.code == "not_quicken" and name in str(caught.value)

    def test_a_date_off_noon_is_counted(self, tmp_path: Path) -> None:
        """Quicken stores a calendar date at 12:00 UTC. A row at another time
        of day is read as its UTC day and counted: that day can be one off
        the register's."""
        file = _file(tmp_path)
        account = file.add_account("Brokerage One")
        fund = file.add_security("EXAMPLE FUND A", "EXA")
        file.add_action(account, fund, DAY, store.BUY, units="10")
        odd = file.add_action(account, fund, DAY + timedelta(days=1), store.BUY, units="1")
        path = file.close()
        with sqlite3.connect(path) as db:
            db.execute(
                "UPDATE ZTRANSACTION SET ZENTEREDDATE = ZENTEREDDATE + 39600 WHERE Z_PK = ?",
                (odd,),
            )
        source = quicken.read(path)
        assert source.stats["off_noon_dates"] == 1
        position = source.positions[("Brokerage One", "EXAMPLE FUND A")]
        assert [h.on for h in position.holdings()] == [DAY, DAY + timedelta(days=1)]

    def test_the_dump_is_canonical(self, tmp_path: Path) -> None:
        """What the import archives: the same file, the same text; what the
        reader took and nothing else; decimal strings."""
        file = _file(tmp_path)
        account = file.add_account("Brokerage One")
        fund = file.add_security("EXAMPLE FUND A", "EXA")
        file.add_action(account, fund, DAY, store.BUY, units="0.1", amount="-10.10")
        file.add_quote(fund, DAY, "101.5")
        path = file.close()
        first = quicken.dump(quicken.read(path))
        assert first == quicken.dump(quicken.read(path))
        document = json.loads(first)
        assert document["format"] == "quicken-mac-investments"
        assert document["positions"][0]["changes"] == [
            {"date": DAY.isoformat(), "action": "buy", "units": "0.1", "ratio": None}
        ]
        assert document["securities"][0]["closes"] == [[DAY.isoformat(), "101.5000000000"]]
        assert document["accounts"][0]["cash"][0]["amount"] == "-10.10"


# ---------------------------------------------------------------------------
# A file that carries SQL of its own (#878)
# ---------------------------------------------------------------------------

# What every refusal of a file the reader will not run or read says.
NOT_READABLE = "is not a Quicken for Mac data file Purser can read"
# A view body that takes a while, and a value that is large: if either ran,
# the read would be slow or large. Small enough that an unguarded reader
# finishes, so the test fails rather than hangs without the guards.
_COUNTING = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000000) "
    "SELECT count(*) AS n FROM c"
)
_LARGE = "zeroblob(64 * 1024 * 1024)"


def _ordinary(tmp_path: Path) -> store.InvestmentStore:
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10", amount="-1000")
    file.add_quote(fund, DAY, "100")
    return file


class TestUntrustedFile:
    """The investment reader opens the file through the register reader's
    hardened ``_open`` with its own tables: the same refusals cover them."""

    @pytest.mark.parametrize(
        ("script", "what"),
        [
            pytest.param(
                "ALTER TABLE ZSECURITYQUOTE RENAME TO OLDQUOTE; CREATE VIRTUAL TABLE "
                "ZSECURITYQUOTE USING fts5(ZSECURITY, ZQUOTEDATE, ZCLOSINGPRICE, ZDELETIONCOUNT); "
                "INSERT INTO ZSECURITYQUOTE SELECT ZSECURITY, ZQUOTEDATE, ZCLOSINGPRICE, "
                "ZDELETIONCOUNT FROM OLDQUOTE;",
                "ZSECURITYQUOTE is a virtual table",
                id="quotes-full-text-table",
            ),
            pytest.param(
                "ALTER TABLE ZSECURITY RENAME TO OLDSECURITY; CREATE VIEW anything AS "
                "SELECT 1 AS id, 1 AS Z_PK, CAST(n AS TEXT) AS ZNAME, NULL AS ZTICKER, "
                f"NULL AS ZDELETIONCOUNT FROM ({_COUNTING}); CREATE VIRTUAL TABLE ZSECURITY "
                "USING fts5(Z_PK, ZNAME, ZTICKER, ZDELETIONCOUNT, content='anything', "
                "content_rowid='id');",
                "it defines views (anything)",
                id="securities-full-text-table-over-a-view",
            ),
            pytest.param(
                "ALTER TABLE ZLOT RENAME TO OLDLOT; CREATE VIRTUAL TABLE ZLOT USING "
                "rtree(Z_PK, ZPOSITION, ZLATESTUNITS);",
                "ZLOT is a virtual table",
                id="lots-r-tree",
            ),
            pytest.param(
                "ALTER TABLE ZSECURITYQUOTE RENAME TO OLDQUOTE; CREATE TABLE ZSECURITYQUOTE "
                "(Z_PK INTEGER PRIMARY KEY, ZSECURITY INTEGER, ZQUOTEDATE TIMESTAMP, "
                f"ZCLOSINGPRICE AS ({_LARGE}) VIRTUAL, ZDELETIONCOUNT INTEGER); "
                "INSERT INTO ZSECURITYQUOTE (ZSECURITY, ZQUOTEDATE) "
                "SELECT ZSECURITY, ZQUOTEDATE FROM OLDQUOTE;",
                "ZSECURITYQUOTE has computed columns (ZCLOSINGPRICE)",
                id="quotes-computed-column",
            ),
            pytest.param(
                f"DROP TABLE Z_METADATA; CREATE VIEW z_metadata AS "
                f"SELECT CAST(n AS BLOB) AS Z_PLIST FROM ({_COUNTING});",
                "it defines views (z_metadata)",
                id="metadata-view-lower-case",
            ),
        ],
    )
    def test_a_name_the_reader_reads_must_be_a_plain_table(
        self, tmp_path: Path, script: str, what: str
    ) -> None:
        file = _ordinary(tmp_path)
        try:
            file.db.executescript(script)
        except sqlite3.OperationalError as exc:  # a build without FTS5 or R-Tree
            if "no such module" in str(exc):
                pytest.skip(str(exc))
            raise
        path = file.close()
        started = time.monotonic()
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(path, standalone=True)
        assert time.monotonic() - started < 5  # refused before anything ran
        assert caught.value.code == "not_quicken"
        assert NOT_READABLE in str(caught.value) and what in str(caught.value)

    def test_the_connection_reads_only_the_investment_tables(self, tmp_path: Path) -> None:
        """Its allowlist is its own tables and columns, and nothing more."""
        path = _ordinary(tmp_path).close()
        with quicken._open(path, reads=quicken._READS) as (connection, _notes):
            assert connection.execute(
                'SELECT "ZCLOSINGPRICE" FROM "ZSECURITYQUOTE" ORDER BY COALESCE("ZQUOTEDATE", 0)'
            ).fetchall()
            for statement in (
                'SELECT "ZAFTERPOSITIONUNITS" FROM "ZLOTMOD"',  # a column it does not read
                "SELECT abs(-1)",
                "SELECT * FROM ZSECURITY",
            ):
                with pytest.raises(sqlite3.DatabaseError):
                    connection.execute(statement).fetchall()

    def test_a_split_term_of_unbounded_size_is_no_split(self, tmp_path: Path) -> None:
        """A file chooses its columns' types: a downloaded split whose term is
        text for an enormous power of ten reads as no split, in a moment
        (#878 re-test). In a child process with a hard limit."""
        file = _ordinary(tmp_path)
        file.db.executescript(
            "DROP TABLE ZSECURITYSPLIT; CREATE TABLE ZSECURITYSPLIT (Z_PK INTEGER PRIMARY KEY, "
            "Z_ENT INTEGER, ZSECURITY INTEGER, ZSPLITDATE TIMESTAMP, ZNUMERATOR TEXT, "
            "ZDENOMINATOR TEXT, ZDELETIONCOUNT INTEGER);"
        )
        for numerator, denominator in (("1E+20000000", "1"), ("1", "1E-20000000")):
            file.db.execute(
                "INSERT INTO ZSECURITYSPLIT (ZSECURITY, ZSPLITDATE, ZNUMERATOR, ZDENOMINATOR) "
                "SELECT Z_PK, ?, ?, ? FROM ZSECURITY",
                (store.stamp(DAY), numerator, denominator),
            )
        outcome, took = read_in_child(file.close(), "purser.core.quicken_mac_investments")
        assert took < 10
        assert outcome == "accepted ModelBundle 1\n"
        assert quicken.split_ratio("1E+20000000", "1") is None
        assert quicken.split_ratio("1", "1E-20000000") is None
        assert quicken.to_decimal("1E+999999999999") is None
        assert quicken.split_ratio("2", "1") == Fraction(2)

    def test_a_metadata_label_is_taken_only_as_bounded_text(self, tmp_path: Path) -> None:
        shared: list[object] = ["synthetic"]
        for _ in range(60):
            shared = [shared, shared]
        file = _ordinary(tmp_path)
        file.db.execute(
            "UPDATE Z_METADATA SET Z_PLIST = ?",
            (
                plistlib.dumps(
                    {"NSStoreModelVersionIdentifiers": [shared]}, fmt=plistlib.FMT_BINARY
                ),
            ),
        )
        outcome, took = read_in_child(file.close(), "purser.core.quicken_mac_investments")
        assert took < 10
        assert outcome == "accepted None\n"

    def test_a_value_of_the_wrong_kind_is_refused_in_words(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not a 500: whatever value of the wrong kind trips the reader, the
        answer is the reader's sentence."""
        path = _ordinary(tmp_path).close()

        def trips(*args: object) -> None:
            raise ValueError("synthetic")

        monkeypatch.setattr(quicken, "_read", trips)
        with pytest.raises(quicken.QuickenFileError) as caught:
            quicken.read(path)
        assert caught.value.code == "not_quicken"
        assert "a value of a kind Quicken does not write" in str(caught.value)

    @pytest.mark.parametrize("how", sorted(DISGUISES))
    def test_a_catalog_cell_sqlite_reads_otherwise_is_refused(
        self, tmp_path: Path, how: str
    ) -> None:
        """A view standing in for ZLOTMOD (a table only this reader reads),
        its catalog row rewritten so SQLite still loads it as a view: refused
        from the catalog, before anything is compiled."""
        file = _ordinary(tmp_path)
        file.db.executescript("DROP TABLE ZLOTMOD; " + chained_view("ZLOTMOD", 16))
        path = disguise(file.close(), DISGUISES[how].format(name="ZLOTMOD"))
        outcome, took = read_in_child(path, "purser.core.quicken_mac_investments")
        assert took < 10
        assert outcome.startswith("not_quicken"), outcome
        assert "its catalog is not written the way SQLite writes it" in outcome

    def test_an_index_on_the_catalog_is_refused(self, tmp_path: Path) -> None:
        """ZLOTMOD really a view, the catalog's index showing it as a table:
        refused from the catalog table itself (#878, third re-test)."""
        path = index_on_catalog(
            _ordinary(tmp_path).close(), "ZLOTMOD", chained_view("ZLOTMOD", 16), shown=True
        )
        outcome, took = read_in_child(path, "purser.core.quicken_mac_investments")
        assert took < 10
        assert outcome.startswith("not_quicken"), outcome
        assert "its catalog is not written the way SQLite writes it" in outcome


@pytest.mark.parametrize(
    ("depth", "label", "what"),
    [
        (33, "Level", "a category nests more than 32 levels deep"),
        (2, "x" * 600, "a category's path is longer than 1,024 characters"),
    ],
)
def test_a_category_chain_quicken_does_not_write_is_refused(
    tmp_path: Path, depth: int, label: str, what: str
) -> None:
    """The investment reader bounds its category paths as the register
    reader does (#1081 review)."""
    file = _file(tmp_path)
    account = file.add_account("Brokerage One")
    fund = file.add_security("EXAMPLE FUND A", "EXA")
    file.add_action(account, fund, DAY, store.BUY, units="10", amount="-1000")
    parent: int | None = None
    for level in range(depth):
        parent = file.add_category(f"{label} {level}", store.EXPENSE, parent=parent)
    with pytest.raises(quicken.QuickenFileError) as caught:
        quicken.read(file.close())
    assert caught.value.code == "not_quicken"
    assert what in str(caught.value)


@pytest.mark.parametrize(
    "kind", ["security", "ticker", "payee", "account", "currency", "category", "category count"]
)
def test_a_shared_name_longer_than_quicken_writes_is_refused(tmp_path: Path, kind: str) -> None:
    """The investment reader bounds the names rows share as the register
    reader does, and the categories it reads (#1081 review)."""
    long = "n" * 1025
    file = _file(tmp_path)
    account = file.add_account(
        long if kind == "account" else "Brokerage One",
        currency=long if kind == "currency" else "USD",
    )
    fund = file.add_security(
        long if kind == "security" else "EXAMPLE FUND A", long if kind == "ticker" else "EXA"
    )
    category = file.add_category(long if kind == "category" else "Synthetic Fees", store.EXPENSE)
    for _ in range(2000):
        file.add_action(account, fund, DAY, store.BUY, units="1", amount="-10")
        file.add_cash(
            account,
            DAY,
            "-1.00",
            category=category,
            payee=long if kind == "payee" else "Synthetic A",
        )
    if kind == "category count":
        file.db.executemany(
            "INSERT INTO ZTAG (Z_ENT, ZNAME, ZTYPE) VALUES (?, ?, 1)",
            [(store.ENTITIES["CategoryTag"][0], f"Synthetic {i}") for i in range(20_001)],
        )
    started = time.monotonic()
    with pytest.raises(quicken.QuickenFileError) as caught:
        quicken.read(file.close())
    assert time.monotonic() - started < 5
    assert caught.value.code == "not_quicken"
    expected = (
        "it names more than 20,000 categories"
        if kind == "category count"
        else "a name is longer than 1,024 characters"
    )
    assert expected in str(caught.value)


def test_an_unnamed_account_keyed_by_long_text_gets_a_short_name(tmp_path: Path) -> None:
    """A file may store text where Quicken keeps a number; the name made
    from the key for an unnamed account is a name rows share, so the key is
    shown cut (#1081 review)."""
    file = _file(tmp_path)
    file.add_account("Brokerage One")
    # An untyped key column, which can hold text.
    file.db.executescript(
        "ALTER TABLE ZACCOUNT RENAME TO OLDACCOUNT; "
        "CREATE TABLE ZACCOUNT (Z_PK, Z_ENT INTEGER, ZNAME VARCHAR, ZTYPENAME VARCHAR, "
        "ZCLOSED INTEGER, ZCLOSEDDATE TIMESTAMP, ZCURRENCY VARCHAR, ZDELETIONCOUNT INTEGER); "
        "INSERT INTO ZACCOUNT SELECT * FROM OLDACCOUNT; DROP TABLE OLDACCOUNT;"
    )
    file.db.execute(
        "INSERT INTO ZACCOUNT (Z_PK, Z_ENT, ZNAME, ZTYPENAME, ZCLOSED, ZDELETIONCOUNT) "
        "VALUES (?, ?, NULL, 'BROKERAGENORMAL', 0, 0)",
        ("k" * 4000, store.ENTITIES["Account"][0]),
    )
    source = quicken.read(file.close())
    assert max(len(account.name) for account in source.accounts) < 100
