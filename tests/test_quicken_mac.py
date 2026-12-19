"""The Quicken for Mac data-file reader (issue #810): what it takes from the
Core Data store, what it leaves out and counts, and how it refuses a file it
cannot use. Every store here is built by ``tests.quicken_store`` from
synthetic rows; no database is involved."""

import json
import plistlib
import re
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

import pytest

from purser.core import quicken_mac
from purser.core.quicken_mac import QuickenFileError
from tests import quicken_dataset as dataset
from tests.quicken_store import CLEARED, RECONCILED, UNCLEARED, Line, QuickenStore, stamp

DAY = date(2024, 3, 5)


@pytest.fixture
def store(tmp_path: Path) -> QuickenStore:
    return QuickenStore(tmp_path / "data")


def rows_of(source: quicken_mac.QuickenFile, account: str) -> list[quicken_mac.QuickenTransaction]:
    return source.transactions.get(account, [])


def _account(name: str, quicken_type: str = "CHECKING") -> quicken_mac.QuickenAccount:
    return quicken_mac.QuickenAccount(
        name=name,
        quicken_type=quicken_type,
        suggested_type="checking",
        investment=False,
        closed=False,
        closed_on=None,
        currency="USD",
    )


class TestAccountByName:
    """``QuickenFile.account`` (#930 item 2): a lookup by name, not a scan."""

    def test_the_first_account_with_a_repeated_name_wins(self) -> None:
        first, second = _account("Synthetic Checking"), _account("Synthetic Checking", "SAVINGS")
        source = quicken_mac.QuickenFile(accounts=[first, _account("Other"), second])
        assert source.account("Synthetic Checking") is first
        assert source.account("Missing") is None

    def test_accounts_added_or_replaced_after_a_lookup_are_found(self) -> None:
        source = quicken_mac.QuickenFile(accounts=[_account("A")])
        assert source.account("B") is None
        later = _account("B")
        source.accounts.append(later)
        assert source.account("B") is later
        source.accounts.insert(0, _account("B", "SAVINGS"))
        assert source.account("B") is source.accounts[0]
        source.accounts = [_account("C")]
        assert source.account("B") is None
        assert source.account("C") is source.accounts[0]

    def test_a_file_read_from_disk_finds_each_account(self, tmp_path: Path) -> None:
        source = quicken_mac.read(dataset.build_store(tmp_path / "data"))
        assert source.accounts
        for account in source.accounts:
            assert source.account(account.name) is account


class TestAccounts:
    def test_types_closed_state_and_currency(self, store: QuickenStore) -> None:
        for name, type_name in [
            ("Example Checking", "CHECKING"),
            ("Example Savings", "SAVINGS"),
            ("Example Card", "CREDITCARD"),
            ("Example Wallet", "CASH"),
            ("Example Line", "CREDITLINE"),
            ("Example Car Loan", "AUTO"),
            ("Example Mortgage", "MORTGAGE"),
            ("Example Student Loan", "STUDENT"),
            ("Example House", "REALESTATE"),
            ("Example Brokerage", "BROKERAGENORMAL"),
            ("Example IRA", "RETIREMENTIRA"),
            ("Example 401k", "DEFERREDCOMPRETIREMENT401K"),
            ("Example Unknown", "SOMETHINGNEW"),
        ]:
            store.add_account(name, type_name)
        store.add_account("Example Closed", "CREDITCARD", closed_on=date(2022, 6, 30))
        store.add_account("Example No Currency", currency=None)
        source = quicken_mac.read(store.close())

        suggested = {a.name: a.suggested_type for a in source.accounts}
        assert suggested == {
            "Example Checking": "checking",
            "Example Savings": "savings",
            "Example Card": "credit_card",
            "Example Wallet": "cash",
            "Example Line": "loan",
            "Example Car Loan": "loan",
            "Example Mortgage": "loan",
            "Example Student Loan": "loan",
            "Example House": "property",
            "Example Brokerage": "brokerage",
            "Example IRA": "brokerage",
            "Example 401k": "brokerage",
            "Example Unknown": None,  # no guess: the person chooses
            "Example Closed": "credit_card",
            "Example No Currency": "checking",
        }
        investment = {a.name for a in source.accounts if a.investment}
        assert investment == {"Example Brokerage", "Example IRA", "Example 401k"}
        closed = source.account("Example Closed")
        assert closed is not None
        assert (closed.closed, closed.closed_on) == (True, date(2022, 6, 30))
        assert closed.quicken_type == "CREDITCARD"
        open_one = source.account("Example Checking")
        assert open_one is not None and (open_one.closed, open_one.closed_on) == (False, None)
        no_currency = source.account("Example No Currency")
        assert no_currency is not None and no_currency.currency == "USD"
        assert source.model_version == "ModelBundle 1"

    def test_two_accounts_of_one_name_stay_apart(self, store: QuickenStore) -> None:
        first = store.add_account("Example Twin")
        second = store.add_account("Example Twin")
        store.row(first, DAY, "-1.00", payee="Synthetic One")
        store.row(second, DAY, "-2.00", payee="Synthetic Two")
        source = quicken_mac.read(store.close())
        assert [a.name for a in source.accounts] == ["Example Twin", f"Example Twin ({second})"]
        assert len(source.transactions) == 2


class TestRows:
    def test_date_is_the_register_date_and_posted_is_only_a_fallback(
        self, store: QuickenStore
    ) -> None:
        account = store.add_account("Example Checking")
        # The bank posted it three days after the date in the register.
        store.row(account, DAY, "-10.00", payee="Synthetic A", posted=date(2024, 3, 8))
        # Typed by hand: no posted date at all.
        store.row(account, date(2024, 3, 6), "-11.00", payee="Synthetic B")
        pk, _ = store.row(account, DAY, "-12.00", payee="Synthetic C", posted=date(2024, 3, 9))
        store.sql("UPDATE ZTRANSACTION SET ZENTEREDDATE = NULL WHERE Z_PK = ?", (pk,))
        source = quicken_mac.read(store.close())
        dates = {r.payee: r.date for r in rows_of(source, "Example Checking")}
        assert dates == {
            "Synthetic A": DAY,
            "Synthetic B": date(2024, 3, 6),
            "Synthetic C": date(2024, 3, 9),
        }

    def test_amounts_come_out_of_sqlite_floats_as_exact_cents(self, store: QuickenStore) -> None:
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-12.34", payee="Synthetic Cents")
        store.row(account, DAY, "500", payee="Synthetic Whole")
        store.row(account, DAY, "-1234567.89", payee="Synthetic Large")
        sum_pk, _ = store.row(account, DAY, "0", payee="Synthetic Float Sum")
        # 0.1 + 0.2 computed in binary floating point is 0.30000000000000004.
        store.sql("UPDATE ZTRANSACTION SET ZAMOUNT = 0.1 + 0.2 WHERE Z_PK = ?", (sum_pk,))
        half_pk, _ = store.row(account, DAY, "0", payee="Synthetic Half Cent")
        store.sql("UPDATE ZTRANSACTION SET ZAMOUNT = 2.5 / 1000 * 3 WHERE Z_PK = ?", (half_pk,))
        null_pk, _ = store.row(account, DAY, "0", payee="Synthetic Null")
        store.sql("UPDATE ZTRANSACTION SET ZAMOUNT = NULL WHERE Z_PK = ?", (null_pk,))
        path = store.close()

        with sqlite3.connect(path) as db:
            kinds = dict(
                db.execute(
                    "SELECT p.ZNAME, typeof(t.ZAMOUNT) FROM ZTRANSACTION t"
                    " JOIN ZUSERPAYEE p ON p.Z_PK = t.ZUSERPAYEE"
                )
            )
        # The store really holds floats, as a Quicken file does.
        assert kinds["Synthetic Cents"] == "real"
        assert kinds["Synthetic Float Sum"] == "real"
        assert kinds["Synthetic Whole"] == "integer"

        amounts = {r.payee: r.amount for r in rows_of(quicken_mac.read(path), "Example Checking")}
        assert amounts == {
            "Synthetic Cents": Decimal("-12.34"),
            "Synthetic Whole": Decimal("500.00"),
            "Synthetic Large": Decimal("-1234567.89"),
            "Synthetic Float Sum": Decimal("0.30"),
            "Synthetic Half Cent": Decimal("0.01"),
            "Synthetic Null": Decimal("0.00"),
        }
        for amount in amounts.values():
            assert isinstance(amount, Decimal)
            assert amount.as_tuple().exponent == -2  # what an export prints

    def test_to_cents_refuses_what_is_not_a_finite_number(self) -> None:
        assert quicken_mac.to_cents("12.345") == Decimal("12.34")  # half to even
        assert quicken_mac.to_cents("12.355") == Decimal("12.36")
        assert quicken_mac.to_cents(7) == Decimal("7.00")
        assert quicken_mac.to_cents(None) == Decimal("0.00")
        for bad in ("NaN", "Infinity", "twelve", b"12", True):
            assert quicken_mac.to_cents(bad) is None

    def test_payee_memo_check_number_and_cleared_state(self, store: QuickenStore) -> None:
        account = store.add_account("Example Checking")
        store.row(
            account,
            DAY,
            "-45.00",
            payee="  Synthetic Plumber ",
            memo="kitchen tap",
            check="1042",
            status=RECONCILED,
        )
        store.row(account, DAY, "-1.00", payee="Synthetic Cleared", status=CLEARED)
        store.row(account, DAY, "-2.00", payee="Synthetic Open", status=UNCLEARED)
        store.row(account, DAY, "-3.00", payee="Synthetic Unset", status=None)
        store.row(account, DAY, "-4.00")  # no payee at all
        source = quicken_mac.read(store.close())
        by_amount = {r.amount: r for r in rows_of(source, "Example Checking")}
        plumber = by_amount[Decimal("-45.00")]
        assert (plumber.payee, plumber.memo, plumber.check_number) == (
            "Synthetic Plumber",
            "kitchen tap",
            "1042",
        )
        assert (plumber.cleared, plumber.reconciled) == (True, True)
        assert (by_amount[Decimal("-1.00")].cleared, by_amount[Decimal("-1.00")].reconciled) == (
            True,
            False,
        )
        assert not by_amount[Decimal("-2.00")].cleared
        assert not by_amount[Decimal("-3.00")].cleared
        assert by_amount[Decimal("-4.00")].payee is None

    def test_category_paths_and_quickens_own_placeholders(self, store: QuickenStore) -> None:
        account = store.add_account("Example Checking")
        food = store.add_category("Food")
        groceries = store.add_category("Groceries", parent=food)
        organic = store.add_category("Organic", parent=groceries)
        salary = store.add_category("Salary", kind="income")
        store.add_user_tag("Example Trip")  # a tag, never a category
        store.row(account, DAY, "-10.00", payee="Synthetic A", category=organic)
        store.row(account, DAY, "100.00", payee="Synthetic B", category=salary)
        store.row(account, DAY, "-11.00", payee="Synthetic C")  # Uncategorized
        store.row(account, DAY, "-12.00", payee="Synthetic D", category=store.adjustment_tag)
        store.row(account, DAY, "-13.00", payee="Synthetic E", category=store.transfer_tag)
        source = quicken_mac.read(store.close())
        categories = {r.payee: r.lines[0].category for r in rows_of(source, "Example Checking")}
        assert categories == {
            "Synthetic A": "Food:Groceries:Organic",
            "Synthetic B": "Salary",
            "Synthetic C": None,
            "Synthetic D": "Adjustment",
            "Synthetic E": "Transfer",
        }
        assert source.category_kinds == {
            "Food": "expense",
            "Food:Groceries": "expense",
            "Food:Groceries:Organic": "expense",
            "Salary": "income",
        }
        assert source.stats["transfer_categories"] == 1

    def test_split_lines_keep_their_order_and_memos(self, store: QuickenStore) -> None:
        account = store.add_account("Example Checking")
        salary = store.add_category("Salary", kind="income")
        tax = store.add_category("Tax")
        store.row(
            account,
            DAY,
            "900.00",
            payee="Synthetic Employer",
            memo="pay",
            lines=[Line("1000.00", salary, "gross"), Line("-100.00", tax)],
        )
        (row,) = rows_of(quicken_mac.read(store.close()), "Example Checking")
        assert [(line.amount, line.category, line.memo) for line in row.lines] == [
            (Decimal("1000.00"), "Salary", "gross"),
            (Decimal("-100.00"), "Tax", None),
        ]
        assert (row.amount, row.memo) == (Decimal("900.00"), "pay")

    def test_deleted_rows_and_lines_are_counted_not_read(self, store: QuickenStore) -> None:
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic Kept")
        gone, _ = store.row(account, DAY, "-99.00", payee="Synthetic Deleted")
        store.delete(gone)
        source = quicken_mac.read(store.close())
        assert [r.payee for r in rows_of(source, "Example Checking")] == ["Synthetic Kept"]
        assert source.stats["deleted_rows"] == 1
        assert source.stats["deleted_lines"] == 1
        assert source.stats["transactions"] == 1


class TestOpeningBalances:
    def test_an_opening_balance_is_known_by_its_payee_or_source_not_its_category(
        self, store: QuickenStore
    ) -> None:
        by_payee = store.add_account("Example By Payee")
        by_source = store.add_account("Example By Source")
        adjusted = store.add_account("Example Adjusted")
        live = store.sql  # the "Live Opening Balance" payee newer files use
        live(
            "INSERT INTO ZUSERPAYEE (Z_PK, Z_ENT, ZNAME, ZINTERNALNAME)"
            " VALUES (900, 40, 'Live Opening Balance', 'Live Opening Balance')"
        )
        store.row(by_payee, DAY, "150.00", payee_pk=900, category=store.adjustment_tag, status=None)
        store.row(
            by_source,
            DAY,
            "75.00",
            payee="Synthetic Start",
            category=store.adjustment_tag,
            datasource="OPENING",
        )
        # A reconcile adjustment shares the category and is an ordinary row.
        store.row(
            adjusted,
            DAY,
            "-3.21",
            payee="Balance Adjustment",
            category=store.adjustment_tag,
            datasource="RECONCILE_ADJ",
        )
        source = quicken_mac.read(store.close())
        assert [r.kind for r in rows_of(source, "Example By Payee")] == ["opening"]
        assert [r.kind for r in rows_of(source, "Example By Source")] == ["opening"]
        (adjustment,) = rows_of(source, "Example Adjusted")
        assert (adjustment.kind, adjustment.lines[0].category) == ("cash", "Adjustment")

        parsed = quicken_mac.to_qif_file(source)
        (opening,) = parsed.transactions["Example By Payee"]
        assert opening.opening and opening.category is None and opening.transfer_account is None
        assert opening.payee == "Live Opening Balance"
        assert not parsed.transactions["Example Adjusted"][0].opening


class TestTransfers:
    def test_a_link_names_the_other_accounts_line_by_its_quicken_id(
        self, store: QuickenStore
    ) -> None:
        checking = store.add_account("Example Checking")
        savings = store.add_account("Example Savings", "SAVINGS")
        # Make primary keys and quicken ids disagree, as they do in a real file:
        # a join on the primary key would land on the wrong line.
        for n in range(3):
            store.row(checking, DAY, f"-{n + 1}.00", payee=f"Synthetic Filler {n}")
        store.transfer(
            checking, savings, DAY, "200.00", target_day=date(2024, 3, 7), payee="Synthetic Move"
        )
        source = quicken_mac.read(store.close())
        out = next(r for r in rows_of(source, "Example Checking") if r.payee == "Synthetic Move")
        (incoming,) = rows_of(source, "Example Savings")
        assert (out.lines[0].transfer_account, out.lines[0].peer_date) == (
            "Example Savings",
            date(2024, 3, 7),
        )
        assert (incoming.lines[0].transfer_account, incoming.lines[0].peer_date) == (
            "Example Checking",
            DAY,
        )
        assert out.lines[0].category is None
        assert source.stats["linked_transfers"] == 2
        assert source.stats["unlinked_transfers"] == 0

    def test_a_transfer_line_inside_a_split(self, store: QuickenStore) -> None:
        checking = store.add_account("Example Checking")
        savings = store.add_account("Example Savings", "SAVINGS")
        salary = store.add_category("Salary", kind="income")
        _, (_, out_line) = store.row(
            checking,
            DAY,
            "900.00",
            payee="Synthetic Employer",
            lines=[Line("1000.00", salary), Line("-100.00")],
        )
        _, (in_line,) = store.row(savings, DAY, "100.00", payee="Synthetic Employer")
        store.link(out_line, in_line)
        source = quicken_mac.read(store.close())
        (paycheck,) = rows_of(source, "Example Checking")
        assert [(line.category, line.transfer_account) for line in paycheck.lines] == [
            ("Salary", None),
            (None, "Example Savings"),
        ]
        parsed = quicken_mac.to_qif_file(source)
        (row,) = parsed.transactions["Example Checking"]
        assert [(s.category, s.transfer_account, s.peer_date) for s in row.splits] == [
            ("Salary", None, None),
            (None, "Example Savings", DAY),
        ]

    def test_what_links_nothing_stays_in_its_own_register(self, store: QuickenStore) -> None:
        checking = store.add_account("Example Checking")
        savings = store.add_account("Example Savings", "SAVINGS")
        # Names an account, as an old import or a reminder leaves it: no peer.
        _, (named,) = store.row(checking, DAY, "-10.00", payee="Synthetic Named")
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ?, ZCATEGORYTAG = ?"
            " WHERE ZQUICKENID = ?",
            ("\tExample Savings", store.transfer_tag, named),
        )
        # Points at a line that does not exist.
        _, (dangling,) = store.row(checking, DAY, "-11.00", payee="Synthetic Dangling")
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = '999999' WHERE ZQUICKENID = ?",
            (dangling,),
        )
        # Linked both ways, but the two amounts are not opposite.
        _, (a,) = store.row(checking, DAY, "-12.00", payee="Synthetic Uneven")
        _, (b,) = store.row(savings, DAY, "12.50", payee="Synthetic Uneven")
        store.link(a, b)
        # Points at a line that points somewhere else.
        _, (c,) = store.row(checking, DAY, "-13.00", payee="Synthetic One Way")
        _, (d,) = store.row(savings, DAY, "13.00", payee="Synthetic One Way")
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ? WHERE ZQUICKENID = ?", (str(d), c)
        )
        # Linked to a reminder's line.
        _, (e,) = store.row(checking, DAY, "-14.00", payee="Synthetic To Reminder")
        reminder = store.reminder(savings, DAY, "14.00", payee="Synthetic To Reminder")
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ? WHERE ZPARENT = ?",
            (str(e), reminder),
        )
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER ="
            " (SELECT CAST(ZQUICKENID AS TEXT) FROM ZCASHFLOWTRANSACTIONENTRY WHERE ZPARENT = ?)"
            " WHERE ZQUICKENID = ?",
            (reminder, e),
        )
        source = quicken_mac.read(store.close())
        for row in rows_of(source, "Example Checking") + rows_of(source, "Example Savings"):
            if row.kind == "cash":
                assert row.lines[0].transfer_account is None, row.payee
        named_row = next(
            r for r in rows_of(source, "Example Checking") if r.payee == "Synthetic Named"
        )
        assert named_row.lines[0].category == "Transfer"
        # named, dangling, both uneven sides, one-way, to-reminder.
        assert source.stats["unlinked_transfers"] == 6
        assert source.stats["linked_transfers"] == 0

    def test_a_transfer_to_the_rows_own_account_is_the_old_opening_convention(
        self, store: QuickenStore
    ) -> None:
        account = store.add_account("Example House", "REALESTATE")
        _, (line,) = store.row(account, DAY, "250000.00", payee="Synthetic Start")
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = 'Example House' WHERE ZQUICKENID = ?",
            (line,),
        )
        parsed = quicken_mac.to_qif_file(quicken_mac.read(store.close()))
        (row,) = parsed.transactions["Example House"]
        assert row.transfer_account == "Example House"  # the planner's opening balance


class TestRemindersAndInvestments:
    def test_reminders_belong_to_their_target_account_and_are_flagged(
        self, store: QuickenStore
    ) -> None:
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic Paid")
        store.reminder(account, date(2030, 1, 1), "-80.00", payee="Synthetic Upcoming Bill")
        source = quicken_mac.read(store.close())
        kinds = {r.payee: r.kind for r in rows_of(source, "Example Checking")}
        assert kinds == {"Synthetic Paid": "cash", "Synthetic Upcoming Bill": "reminder"}
        assert source.stats["reminders"] == 1
        parsed = quicken_mac.to_qif_file(source)
        flags = {t.payee: t.scheduled for t in parsed.transactions["Example Checking"]}
        assert flags == {"Synthetic Paid": False, "Synthetic Upcoming Bill": True}

    def test_every_row_of_an_investment_account_is_investment_activity(
        self, store: QuickenStore
    ) -> None:
        brokerage = store.add_account("Example Brokerage", "BROKERAGENORMAL")
        checking = store.add_account("Example Checking")
        store.investment(brokerage, DAY, "-500.00")  # a buy
        store.investment(brokerage, DAY)  # a share move: no cash amount at all
        store.row(brokerage, DAY, "25.00", payee="Synthetic Dividend Sweep")  # a cash row
        store.transfer(checking, brokerage, DAY, "300.00", payee="Synthetic Contribution")
        source = quicken_mac.read(store.close())
        assert {r.kind for r in rows_of(source, "Example Brokerage")} == {"investment"}
        assert source.stats["investment_transactions"] == 4
        parsed = quicken_mac.to_qif_file(source)
        assert parsed.investment_accounts == {"Example Brokerage"}
        assert all(t.investment for t in parsed.transactions["Example Brokerage"])
        # The bank side still names the investment account it paid into.
        (contribution,) = parsed.transactions["Example Checking"]
        assert contribution.transfer_account == "Example Brokerage"
        assert not contribution.investment


class TestEntitiesAndSchema:
    def test_entities_are_found_by_name_whatever_their_numbers(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic A")
        store.reminder(account, DAY, "-20.00", payee="Synthetic B")
        # Renumber every entity, as another Quicken version would.
        for table in ("ZACCOUNT", "ZTRANSACTION", "ZCASHFLOWTRANSACTIONENTRY", "ZTAG"):
            store.sql(f"UPDATE {table} SET Z_ENT = Z_ENT + 100")
        store.sql("UPDATE ZUSERPAYEE SET Z_ENT = Z_ENT + 100")
        store.sql("UPDATE Z_PRIMARYKEY SET Z_SUPER = Z_SUPER + 100 WHERE Z_SUPER > 0")
        store.sql("UPDATE Z_PRIMARYKEY SET Z_ENT = Z_ENT + 100")
        source = quicken_mac.read(store.close())
        assert sorted(r.kind for r in rows_of(source, "Example Checking")) == ["cash", "reminder"]

    def test_optional_columns_may_be_absent(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic A")
        for table, column in [
            ("ZACCOUNT", "ZCURRENCY"),
            ("ZTRANSACTION", "ZPOSTEDDATE"),
            ("ZTRANSACTION", "ZDATASOURCE"),
            ("ZTRANSACTION", "ZDELETIONCOUNT"),
            ("ZCASHFLOWTRANSACTIONENTRY", "ZDELETIONCOUNT"),
            ("ZUSERPAYEE", "ZINTERNALNAME"),
        ]:
            store.sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        source = quicken_mac.read(store.close())
        (row,) = rows_of(source, "Example Checking")
        assert (row.amount, row.payee) == (Decimal("-10.00"), "Synthetic A")

    def test_the_bundle_folder_resolves_to_its_data_file(self, tmp_path: Path) -> None:
        bundle = tmp_path / "Example.quicken"
        bundle.mkdir()
        store = QuickenStore(bundle / "data")
        store.add_account("Example Checking")
        store.close()
        assert [a.name for a in quicken_mac.read(bundle).accounts] == ["Example Checking"]


class TestRefusals:
    """Each unusable file fails with a QuickenFileError a person can act on:
    never a sqlite3 error, never a traceback."""

    def test_a_file_that_does_not_exist(self, tmp_path: Path) -> None:
        with pytest.raises(QuickenFileError, match="does not exist") as caught:
            quicken_mac.read(tmp_path / "missing")
        assert caught.value.code == "not_found"

    def test_a_folder_that_is_not_a_quicken_bundle(self, tmp_path: Path) -> None:
        with pytest.raises(QuickenFileError, match="Show Package Contents") as caught:
            quicken_mac.read(tmp_path)
        assert caught.value.code == "not_quicken"

    def test_a_sqlite_database_that_is_not_quicken(self, tmp_path: Path) -> None:
        path = tmp_path / "other.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        with pytest.raises(QuickenFileError, match="not a Quicken for Mac data file") as caught:
            quicken_mac.read(path)
        assert caught.value.code == "not_quicken"
        assert "inside the .quicken bundle" in str(caught.value)

    def test_a_text_export_or_any_other_file(self, tmp_path: Path) -> None:
        path = tmp_path / "export.csv"
        path.write_text("Date,Payee,Amount\n2024-03-05,Synthetic,-1.00\n")
        with pytest.raises(QuickenFileError) as caught:
            quicken_mac.read(path)
        assert caught.value.code == "not_a_database"
        assert "Show Package Contents" in str(caught.value)

    def test_an_empty_file(self, tmp_path: Path) -> None:
        path = tmp_path / "data"
        path.write_bytes(b"")
        with pytest.raises(QuickenFileError, match="is empty") as caught:
            quicken_mac.read(path)
        assert caught.value.code == "not_quicken"

    def test_an_encrypted_file_says_to_remove_the_password(self, tmp_path: Path) -> None:
        # A password-protected file is ciphertext from its first byte: no
        # SQLite header. Deterministic bytes that are not one.
        path = tmp_path / "data"
        path.write_bytes(bytes((i * 37 + 11) % 256 for i in range(8192)))
        with pytest.raises(QuickenFileError, match="remove it in Quicken") as caught:
            quicken_mac.read(path)
        assert caught.value.code == "not_a_database"
        assert "password" in str(caught.value)

    def test_a_newer_schema_names_what_is_missing(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data", model_version="ModelBundle 999")
        store.add_account("Example Checking")
        store.sql("ALTER TABLE ZTRANSACTION RENAME COLUMN ZENTEREDDATE TO ZTRANSACTIONDATE")
        store.sql("ALTER TABLE ZCASHFLOWTRANSACTIONENTRY RENAME COLUMN ZTRANSFER TO ZTRANSFERLINK")
        with pytest.raises(QuickenFileError) as caught:
            quicken_mac.read(store.close())
        message = str(caught.value)
        assert caught.value.code == "unsupported_schema"
        assert "ZTRANSACTION.ZENTEREDDATE" in message
        assert "ZCASHFLOWTRANSACTIONENTRY.ZTRANSFER" in message
        assert "ModelBundle 999" in message
        assert "CSV" in message  # what to do instead

    def test_a_schema_without_the_register_entity(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        store.sql(
            "UPDATE Z_PRIMARYKEY SET Z_NAME = 'LedgerEntry'"
            " WHERE Z_NAME LIKE '%CashFlowTransaction'"
        )
        with pytest.raises(QuickenFileError, match="no CashFlowTransaction records") as caught:
            quicken_mac.read(store.close())
        assert caught.value.code == "unsupported_schema"

    def test_a_file_locked_by_a_running_quicken(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        store.add_account("Example Checking")
        path = store.close()
        writer = sqlite3.connect(path, isolation_level=None)
        try:
            writer.execute("BEGIN EXCLUSIVE")  # what a program writing the file holds
            with pytest.raises(QuickenFileError, match="quit Quicken") as caught:
                quicken_mac.read(path)
            assert caught.value.code == "in_use"
        finally:
            writer.execute("ROLLBACK")
            writer.close()
        assert quicken_mac.read(path).stats["accounts"] == 1  # free again

    def test_unfinished_changes_beside_the_file(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        store.add_account("Example Checking")
        path = store.close()
        (tmp_path / "data-journal").write_bytes(b"\x00" * 512)
        with pytest.raises(QuickenFileError, match="did not quit cleanly") as caught:
            quicken_mac.read(path)
        assert caught.value.code == "in_use"

    def test_a_file_cut_short_while_copying(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "whole")
        account = store.add_account("Example Checking")
        for n in range(400):
            store.row(account, DAY, f"-{n + 1}.00", payee=f"Synthetic Payee {n}", memo="x" * 200)
        whole = store.close().read_bytes()
        path = tmp_path / "data"
        path.write_bytes(whole[: len(whole) // 3])
        with pytest.raises(QuickenFileError, match="copied while Quicken was writing") as caught:
            quicken_mac.read(path)
        assert caught.value.code == "damaged"

    def test_the_reader_never_writes_the_file(self, tmp_path: Path) -> None:
        path = dataset.build_store(tmp_path / "data")
        before = path.read_bytes()
        quicken_mac.read(path)
        assert path.read_bytes() == before
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]


class TestNeverBesideTheFile:
    """The reader creates nothing next to the file it reads, whatever journal
    mode the database is in, and reads what a write-ahead log holds."""

    def _wal_store(self, path: Path) -> QuickenStore:
        store = QuickenStore(path)
        store.db.commit()  # the mode cannot change inside a transaction
        assert store.db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        return store

    def test_a_write_ahead_log_database_without_its_log(self, tmp_path: Path) -> None:
        store = self._wal_store(tmp_path / "data")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic A")
        path = store.close()  # the last connection folds the log into the file
        assert path.read_bytes()[18:20] == b"\x02\x02"  # still a WAL-mode database
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]

        source = quicken_mac.read(path)
        assert [r.payee for r in rows_of(source, "Example Checking")] == ["Synthetic A"]
        assert source.notes == set()
        # A plain read-only open would have left data-shm and data-wal here.
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]

        # The same file arriving alone (an upload) may be missing a log.
        assert quicken_mac.read(path, standalone=True).notes == {"wal_standalone"}
        assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]

    def test_a_log_beside_the_file_is_read_through_a_private_copy(self, tmp_path: Path) -> None:
        store = self._wal_store(tmp_path / "data")
        store.db.execute("PRAGMA wal_autocheckpoint = 0")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic In The Log")
        store.db.commit()
        # Quicken still has the file open: the row above lives in data-wal only.
        before = sorted(p.name for p in tmp_path.iterdir())
        assert before == ["data", "data-shm", "data-wal"]
        sizes = {p.name: p.stat().st_size for p in tmp_path.iterdir()}
        try:
            source = quicken_mac.read(tmp_path / "data")
            # Nothing new beside the file, and nothing there was touched.
            assert sorted(p.name for p in tmp_path.iterdir()) == before
            assert sizes == {name: (tmp_path / name).stat().st_size for name in sizes}
        finally:
            store.db.close()
        assert [r.payee for r in rows_of(source, "Example Checking")] == ["Synthetic In The Log"]
        assert source.notes == {"wal_copied"}

    def test_an_upload_of_the_main_file_alone_misses_what_the_log_held(
        self, tmp_path: Path
    ) -> None:
        """Why the preview warns: ``data`` copied without ``data-wal``."""
        store = self._wal_store(tmp_path / "data")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic Saved")
        store.db.commit()
        store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        store.db.execute("PRAGMA wal_autocheckpoint = 0")
        store.row(account, DAY, "-20.00", payee="Synthetic Only In The Log")
        store.db.commit()
        alone = tmp_path / "upload" / "data"
        alone.parent.mkdir()
        alone.write_bytes((tmp_path / "data").read_bytes())
        store.db.close()
        source = quicken_mac.read(alone, standalone=True)
        assert [r.payee for r in rows_of(source, "Example Checking")] == ["Synthetic Saved"]
        assert "wal_standalone" in source.notes
        assert sorted(p.name for p in alone.parent.iterdir()) == ["data"]

    def test_the_store_is_opened_as_untrusted(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        path = store.close()
        with quicken_mac._open(path) as (connection, notes):
            assert connection.execute("PRAGMA trusted_schema").fetchone() == (0,)
            assert connection.execute("PRAGMA query_only").fetchone() == (1,)
            # Refused by query_only, or first by the authorizer.
            with pytest.raises(sqlite3.DatabaseError):
                connection.execute("CREATE TABLE intruder (x)")
            assert notes == set()

    def test_a_view_in_place_of_a_table_is_refused(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        store.sql("ALTER TABLE ZTAG RENAME TO HIDDENTAG")
        store.sql("CREATE VIEW ZTAG AS SELECT * FROM HIDDENTAG")
        with pytest.raises(QuickenFileError, match=r"defines views \(ZTAG\)") as caught:
            quicken_mac.read(store.close())
        assert caught.value.code == "not_quicken"


# What every refusal of a file the reader will not run or read says.
NOT_READABLE = "is not a Quicken for Mac data file Purser can read"


def crafted(tmp_path: Path, script: str) -> Path:
    """An otherwise ordinary store, changed by ``script``. Synthetic, built
    here; the shapes are the ones the reader must refuse without running."""
    store = QuickenStore(tmp_path / "data")
    account = store.add_account("Example Checking")
    store.row(account, DAY, "-10.00", payee="Synthetic A")
    try:
        store.db.executescript(script)
    except sqlite3.OperationalError as exc:  # a build without FTS5 or R-Tree
        if "no such module" in str(exc):
            pytest.skip(str(exc))
        raise
    return store.close()


def refused(path: Path) -> QuickenFileError:
    """The reader refuses the file, in words, before anything in it ran."""
    started = time.monotonic()
    with pytest.raises(QuickenFileError) as caught:
        quicken_mac.read(path, standalone=True)
    assert time.monotonic() - started < 5
    assert caught.value.code == "not_quicken"
    assert NOT_READABLE in str(caught.value)
    return caught.value


def read_in_child(
    path: Path, reader: str, timeout: float = 30.0, *, before: str = ""
) -> tuple[str, float]:
    """Read ``path`` with ``reader`` in a child process under a hard time
    limit, so a regression that never ends fails the test instead of hanging
    the run (a C call holding the interpreter cannot be interrupted here).
    ``before`` runs first, with the reader module as ``reader`` (a setting
    that would last for the rest of this process, such as SQLite's heap
    limit). Returns the refusal's code and message, or ``accepted <model
    version>``."""
    program = textwrap.dedent(
        f"""
        import importlib, sys
        from pathlib import Path
        reader = importlib.import_module({reader!r})
        {before}
        try:
            result = reader.read(Path(sys.argv[1]), standalone=True)
            print("accepted", result.model_version)
        except reader.QuickenFileError as exc:
            print(exc.code, exc)
        """
    )
    started = time.monotonic()
    try:
        done = subprocess.run(
            [sys.executable, "-c", program, str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=Path(quicken_mac.__file__).resolve().parents[2],
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{reader} still reading {path.name} after {timeout} s")
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout, time.monotonic() - started


_HARDEN = quicken_mac._harden


def traced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every statement the next connection ``_open`` makes runs, the file's
    own (a virtual table's constructor) included."""
    statements: list[str] = []
    harden = _HARDEN  # the real one, even when a test traces twice

    def tracing(connection: sqlite3.Connection, *args: Any) -> None:
        connection.set_trace_callback(statements.append)
        harden(connection, *args)

    monkeypatch.setattr(quicken_mac, "_harden", tracing)
    return statements


def chained_view(name: str, steps: int) -> str:
    """A view whose body costs twice as much to compile with each step."""
    parts = ["c0 AS (SELECT 1 AS a)"] + [
        f"c{n} AS (SELECT 1 AS a FROM c{n - 1} x, c{n - 1} y)" for n in range(1, steps + 1)
    ]
    return f'CREATE VIEW "{name}" AS WITH {", ".join(parts)} SELECT a AS Z_PLIST FROM c{steps};'


# A catalog cell SQLite reads differently from Python (#878, second re-test):
# ``type`` compared without case, every cell read up to a NUL.
DISGUISES = {
    "type-in-capitals": "UPDATE sqlite_master SET type = 'VIEW' WHERE name = '{name}'",
    "type-mixed-case": "UPDATE sqlite_master SET type = 'View' WHERE name = '{name}'",
    "type-as-blob": "UPDATE sqlite_master SET type = CAST(type AS BLOB) WHERE name = '{name}'",
    "nul-in-type": "UPDATE sqlite_master SET type = type || char(0) || 'x' WHERE name = '{name}'",
    "nul-in-name": "UPDATE sqlite_master SET name = name || char(0) || 'x' WHERE name = '{name}'",
}


def index_on_catalog(path: Path, name: str, view: str, *, shown: bool) -> Path:
    """Replace ``name`` by ``view`` and give the file an index on its own
    catalog (#878, third re-test) holding the catalog as it was: with the
    name ``shown`` as a plain table, or left out. SQLite loads the catalog
    from the table but would answer a plain read of it from the index."""
    db = sqlite3.connect(path)
    honest = [
        row
        for row in db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED")
        if shown or row[1] != name
    ]
    db.executescript(f"DROP TABLE {name}; {view}")
    db.execute("CREATE TABLE shown (type text, name text, tbl_name text, sql text)")
    db.executemany("INSERT INTO shown VALUES (?, ?, ?, ?)", honest)
    db.execute("CREATE INDEX catalog_index ON shown (type, name, tbl_name, sql)")
    db.commit()
    db.execute("PRAGMA writable_schema = ON")
    db.execute(
        "UPDATE sqlite_master SET tbl_name = 'sqlite_master', sql = "
        "'CREATE INDEX catalog_index ON sqlite_master(type, name, tbl_name, sql)' "
        "WHERE name = 'catalog_index'"
    )
    db.commit()
    db.close()
    return path


def disguise(path: Path, statement: str) -> Path:
    db = sqlite3.connect(path)
    db.execute("PRAGMA writable_schema = ON")
    db.execute(statement)
    db.commit()
    db.close()
    return path


# A view body that takes a while and one that builds a large value: if
# either ran, the read would be slow or large. Kept small enough that the
# unguarded reader finishes, so the test fails rather than hangs without
# the guards.
_COUNTING = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000000) "
    "SELECT count(*) AS n FROM c"
)
_LARGE = "zeroblob(64 * 1024 * 1024)"


class TestUntrustedFile:
    """The data file comes from whoever uploads it, schema included (#878):
    nothing it carries runs, and a file that tries is refused in words."""

    @pytest.mark.parametrize(
        ("script", "what"),
        [
            pytest.param(
                f"DROP TABLE Z_METADATA; CREATE VIEW Z_METADATA AS "
                f"SELECT CAST(n AS BLOB) AS Z_PLIST FROM ({_COUNTING});",
                "it defines views (Z_METADATA)",
                id="metadata-view",
            ),
            pytest.param(
                f"DROP TABLE Z_METADATA; CREATE VIEW z_metadata AS SELECT {_LARGE} AS Z_PLIST;",
                "it defines views (z_metadata)",
                id="metadata-view-lower-case",
            ),
            pytest.param(
                f"DROP TABLE ZUSERPAYEE; CREATE VIEW anything AS SELECT 1 AS id, 1 AS Z_PK, "
                f"CAST(n AS TEXT) AS ZNAME, NULL AS ZINTERNALNAME FROM ({_COUNTING}); "
                "CREATE VIRTUAL TABLE ZUSERPAYEE USING fts5(Z_PK, ZNAME, ZINTERNALNAME, "
                "content='anything', content_rowid='id');",
                "it defines views (anything)",
                id="full-text-table-over-a-view",
            ),
            pytest.param(
                "ALTER TABLE ZTAG RENAME TO OLDTAG; CREATE VIRTUAL TABLE ZTAG USING "
                "fts5(Z_PK, Z_ENT, ZNAME, ZINTERNALNAME, ZTYPE, ZPARENTCATEGORY); "
                "INSERT INTO ZTAG SELECT Z_PK, Z_ENT, ZNAME, ZINTERNALNAME, ZTYPE, "
                "ZPARENTCATEGORY FROM OLDTAG;",
                "ZTAG is a virtual table",
                id="full-text-table",
            ),
            pytest.param(
                "ALTER TABLE ZTAG RENAME TO OLDTAG; CREATE VIRTUAL TABLE ZTAG USING "
                "rtree(Z_PK, Z_ENT, ZNAME, ZPARENTCATEGORY, ZX); "
                "INSERT INTO ZTAG VALUES (1, 22, 22, 0, 0);",
                "ZTAG is a virtual table",
                id="r-tree",
            ),
            pytest.param(
                "DROP TABLE Z_METADATA; CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, "
                f"Z_PLIST BLOB AS ({_LARGE}) VIRTUAL); "
                "INSERT INTO Z_METADATA (Z_VERSION) VALUES (1);",
                "Z_METADATA has computed columns (Z_PLIST)",
                id="computed-column",
            ),
        ],
    )
    def test_a_name_the_reader_reads_must_be_a_plain_table(
        self, tmp_path: Path, script: str, what: str
    ) -> None:
        error = refused(crafted(tmp_path, script))
        assert what in str(error)
        assert str(tmp_path) in str(error)  # the API replaces the path

    def test_a_view_under_any_name_is_refused_without_compiling_it(self, tmp_path: Path) -> None:
        """A view no reader names, whose body costs twice as much to compile
        with each step (40 steps here), is refused from the catalog in a
        moment: nothing compiles it (#878 re-test). Read in a child process
        with a hard limit, so a regression fails instead of hanging."""
        steps = ["c0 AS (SELECT 1 AS a)"] + [
            f"c{n} AS (SELECT 1 AS a FROM c{n - 1} x, c{n - 1} y)" for n in range(1, 41)
        ]
        path = crafted(
            tmp_path, f"CREATE VIEW anyname AS WITH {', '.join(steps)} SELECT a FROM c40;"
        )
        for reader in ("purser.core.quicken_mac", "purser.core.quicken_mac_investments"):
            outcome, took = read_in_child(path, reader)
            assert took < 10, (reader, took)
            assert outcome.startswith("not_quicken"), (reader, outcome)
            assert "it defines views (anyname)" in outcome

    @pytest.mark.parametrize("how", sorted(DISGUISES))
    def test_a_catalog_cell_sqlite_reads_otherwise_is_refused(
        self, tmp_path: Path, how: str
    ) -> None:
        """A view standing in for Z_METADATA, its catalog row rewritten so
        that SQLite still loads it as a view while Python does not see the
        word ``view``: refused from the catalog by both readers, before
        anything is compiled. 16 steps keep a regression cheap; it would be
        accepted and fail here."""
        path = crafted(tmp_path, "DROP TABLE Z_METADATA; " + chained_view("Z_METADATA", 16))
        disguise(path, DISGUISES[how].format(name="Z_METADATA"))
        for reader in ("purser.core.quicken_mac", "purser.core.quicken_mac_investments"):
            outcome, took = read_in_child(path, reader)
            assert took < 10, (reader, took)
            assert outcome.startswith("not_quicken"), (reader, outcome)
            assert "its catalog is not written the way SQLite writes it" in outcome

    @pytest.mark.parametrize("shown", [True, False], ids=["shown-as-a-table", "left-out"])
    def test_an_index_on_the_catalog_is_refused(self, tmp_path: Path, shown: bool) -> None:
        """A file carrying an index on its own catalog that hides a view
        standing in for Z_METADATA: the check reads the catalog table itself
        (NOT INDEXED) and refuses the index, by both readers, before
        anything is compiled. 16 steps keep a regression cheap."""
        path = index_on_catalog(
            crafted(tmp_path, ""), "Z_METADATA", chained_view("Z_METADATA", 16), shown=shown
        )
        for reader in ("purser.core.quicken_mac", "purser.core.quicken_mac_investments"):
            outcome, took = read_in_child(path, reader)
            assert took < 10, (reader, took)
            assert outcome.startswith("not_quicken"), (reader, outcome)
            assert "its catalog is not written the way SQLite writes it" in outcome

    def test_a_name_from_the_file_is_shown_escaped(self, tmp_path: Path) -> None:
        """A view named with a newline and a terminal escape sequence: the
        refusal shows them escaped, so a terminal prints one line that the
        file did not write (#878, review G10). Through the child too."""
        name = "v\r\nimported 9999 rows\x1b]0;title\x07"
        path = crafted(tmp_path, f'CREATE VIEW "{name}" AS SELECT 1;')
        for message in (str(refused(path)), read_in_child(path, "purser.core.quicken_mac")[0]):
            assert (
                "\n" not in message.rstrip("\n") and "\r" not in message and "\x1b" not in message
            )
            assert "\\x0a" in message and "\\x1b" in message

    def test_an_object_named_like_sqlites_own_is_refused(self, tmp_path: Path) -> None:
        """SQLite names its own objects ``sqlite_*``; a file's table so named
        is not something SQLite wrote."""
        path = crafted(tmp_path, "CREATE TABLE extra_table (x);")
        disguise(
            path,
            "UPDATE sqlite_master SET name = 'sqlite_extra', tbl_name = 'sqlite_extra', "
            "sql = 'CREATE TABLE sqlite_extra (x)' WHERE name = 'extra_table'",
        )
        assert "its catalog is not written the way SQLite writes it" in str(refused(path))

    def test_the_metadata_is_read_only_when_its_table_passed_the_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No statement names a table the catalog check did not approve, even
        one that would fail: without a Z_METADATA table, none mentions it."""
        path = crafted(tmp_path, "DROP TABLE Z_METADATA;")
        issued: list[str] = []
        execute = sqlite3.Connection.execute

        def recording(self: sqlite3.Connection, sql: str, *args: Any) -> sqlite3.Cursor:
            issued.append(sql)
            return execute(self, sql, *args)

        monkeypatch.setattr(quicken_mac._ReaderConnection, "execute", recording)
        assert quicken_mac.read(path).model_version is None
        assert issued  # the recording saw the reader's statements
        assert not any("Z_METADATA" in sql for sql in issued)

    def test_a_disguised_virtual_table_is_refused_from_the_catalog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A virtual table under a reader's name, its row typed ``TABLE``:
        refused from the catalog, its constructor never called."""
        path = crafted(
            tmp_path,
            "DROP TABLE ZUSERPAYEE; "
            "CREATE VIRTUAL TABLE ZUSERPAYEE USING fts5(Z_PK, ZNAME, ZINTERNALNAME);",
        )
        disguise(path, "UPDATE sqlite_master SET type = 'TABLE' WHERE name = 'ZUSERPAYEE'")
        statements = traced(monkeypatch)
        assert "its catalog is not written the way SQLite writes it" in str(refused(path))
        assert statements[-1] == "SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED"

    def test_nothing_the_file_defines_runs_before_the_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With virtual tables and a view over them in the file, the only
        statements that run before the refusal are the reader's own: no
        virtual table is opened, nothing of the file's is compiled."""
        path = crafted(
            tmp_path,
            "CREATE VIRTUAL TABLE ft USING fts5(body); INSERT INTO ft VALUES ('synthetic'); "
            "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); INSERT INTO rt VALUES (1, 0, 1); "
            "CREATE VIEW anything AS SELECT body FROM ft, rt;",
        )
        statements = traced(monkeypatch)
        assert "it defines views (anything)" in str(refused(path))
        assert statements == [
            f"PRAGMA hard_heap_limit = {quicken_mac._HEAP_LIMIT}",
            "PRAGMA trusted_schema = OFF",
            "PRAGMA query_only = ON",
            "PRAGMA temp_store = MEMORY",
            "BEGIN",
            "SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED",
        ]

    def test_a_virtual_table_under_another_name_is_never_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Virtual tables no reader names may stay in the file, which then
        reads as usual; none of them is opened (no statement of theirs runs)."""
        path = crafted(
            tmp_path,
            "CREATE VIRTUAL TABLE ft USING fts5(body); INSERT INTO ft VALUES ('synthetic'); "
            "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); INSERT INTO rt VALUES (1, 0, 1);",
        )
        statements = traced(monkeypatch)
        source = quicken_mac.read(path)
        assert [r.payee for r in rows_of(source, "Example Checking")] == ["Synthetic A"]
        assert "SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED" in statements
        opened = [s for s in statements if re.search(r"\b(ft|rt)\b|ft_|rt_|data_version|stat1", s)]
        assert opened == []

    def test_a_metadata_label_is_taken_only_as_bounded_text(self, tmp_path: Path) -> None:
        """A property list may share one list inside another, so a small value
        decodes to something whose text is astronomically long: the label is
        taken only when it is a string, from a value of bounded size."""
        shared: list[object] = ["synthetic"]
        for _ in range(60):
            shared = [shared, shared]
        nested = plistlib.dumps(
            {"NSStoreModelVersionIdentifiers": [shared]}, fmt=plistlib.FMT_BINARY
        )
        assert len(nested) < 2000
        large = plistlib.dumps({"NSStoreModelVersionIdentifiers": ["x" * (512 * 1024)]})
        for value in (nested, large):
            directory = tmp_path / str(len(value))
            directory.mkdir()
            store = QuickenStore(directory / "data")
            account = store.add_account("Example Checking")
            store.row(account, DAY, "-10.00", payee="Synthetic A")
            store.sql("UPDATE Z_METADATA SET Z_PLIST = ?", (value,))
            outcome, took = read_in_child(store.close(), "purser.core.quicken_mac")
            assert took < 10
            assert outcome == "accepted None\n"

    def test_a_number_of_unbounded_size_is_not_a_number(self) -> None:
        """A file chooses its columns' types, so a number can arrive as text
        of any size: it reads as no number rather than costing without bound."""
        for text in (
            "1E+20000000",
            "1E-20000000",
            "1E+999999999999",
            "1" * 101,
            "1E+13",
            "9" * 20,
            str(2**63 - 1),
        ):
            assert quicken_mac.bounded_decimal(text) is None, text
            assert quicken_mac.to_cents(text) is None, text
        for text, value in (
            ("12.34", "12.34"),
            ("0E-999999999", "0"),
            ("9" * 13, "9" * 13),
            ("-1E-20", "-1E-20"),
        ):
            assert quicken_mac.bounded_decimal(text) == Decimal(value)
        assert quicken_mac.to_cents(2**63 - 1) is None

    def test_a_key_of_the_wrong_kind_is_refused_in_words(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        store.db.executescript(
            "DROP TABLE ZACCOUNT; CREATE TABLE ZACCOUNT (Z_PK, Z_ENT INTEGER, ZNAME VARCHAR, "
            "ZTYPENAME VARCHAR, ZCLOSED INTEGER, ZCLOSEDDATE TIMESTAMP, ZCURRENCY VARCHAR); "
            "INSERT INTO ZACCOUNT VALUES "
            "('not a key', 3, 'Example Checking', 'CHECKING', 0, NULL, 'USD');"
        )
        assert "a value of a kind Quicken does not write" in str(refused(store.close()))

    def test_the_connection_runs_and_reads_only_what_the_reader_needs(self, tmp_path: Path) -> None:
        path = dataset.build_store(tmp_path / "data")
        with quicken_mac._open(path) as (connection, _notes):
            for option in (
                sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW,
                sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,
                sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION,
                sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA,
            ):
                assert connection.getconfig(option) is False
            assert connection.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE) is True
            assert connection.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED) == 0
            assert connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) == 16 * 1024 * 1024
            # The reader's own columns, whatever the case they are named in.
            assert connection.execute('SELECT "ZNAME" FROM "zaccount"').fetchall()
            for statement in (
                "SELECT Z_UUID FROM Z_METADATA",  # a column the reader does not read
                "SELECT * FROM ZACCOUNT",  # Z_ENT among them
                "SELECT abs(-1)",  # any function
                "SELECT ZNAME FROM ZACCOUNT WHERE length(ZNAME) > 0",
                "PRAGMA query_only = OFF",
                "PRAGMA journal_mode",
                "ATTACH DATABASE ':memory:' AS other",
                "SELECT rootpage FROM sqlite_master",
                "PRAGMA main.table_list",
            ):
                with pytest.raises(sqlite3.DatabaseError):
                    connection.execute(statement).fetchall()

    def test_an_ordinary_file_reads_the_same_through_every_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The guards refuse nothing the reader needs: the synthetic dataset
        dumps to the same text with them as without them, and the authorizer
        denies no call along the way."""
        path = dataset.build_store(tmp_path / "data")
        denied: list[tuple[object, ...]] = []
        authorizer = quicken_mac._authorizer

        def recording(reads: Any, plain: Any) -> Callable[..., int]:
            check = authorizer(reads, plain)

            def wrapper(*args: Any) -> int:
                answer = check(*args)
                if answer != sqlite3.SQLITE_OK:
                    denied.append(args)
                return answer

            return wrapper

        monkeypatch.setattr(quicken_mac, "_authorizer", recording)
        guarded = quicken_mac.read(path)
        assert denied == []
        assert guarded.model_version == "ModelBundle 1"

        def unguarded(connection: sqlite3.Connection, reads: Any, budget: float) -> None:
            connection.execute("PRAGMA trusted_schema = OFF")
            connection.execute("PRAGMA query_only = ON")
            # Every table the reader names counts as checked: no guard at all.
            connection.plain_tables = {quicken_mac._fold(table) for table in reads}  # type: ignore[attr-defined]

        monkeypatch.setattr(quicken_mac, "_harden", unguarded)
        monkeypatch.setattr(quicken_mac, "_refuse_what_is_not_a_table", lambda *args: None)
        plain = quicken_mac.read(path)
        assert quicken_mac.dump(guarded) == quicken_mac.dump(plain)
        assert guarded.stats == plain.stats

    def test_a_value_larger_than_the_limit_is_refused(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        account = store.add_account("Example Checking")
        store.row(account, DAY, "-10.00", payee="Synthetic A", memo="m" * (17 * 1024 * 1024))
        assert "larger than Purser allows" in str(refused(store.close()))

    def test_a_read_that_outlasts_the_time_budget_is_stopped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A minute plus a second per MiB of the file; here none at all."""
        assert quicken_mac._time_budget(Path("/nonexistent")) == 60.0
        monkeypatch.setattr(quicken_mac, "_TIME_BUDGET_BASE_SECONDS", 0.0)
        monkeypatch.setattr(quicken_mac, "_TIME_BUDGET_SECONDS_PER_MIB", 0.0)
        monkeypatch.setattr(quicken_mac, "_PROGRESS_STEPS", 1)
        error = refused(dataset.build_store(tmp_path / "data"))
        assert "took longer than Purser allows" in str(error)

    def test_dates_outside_the_plausible_range_are_not_dates(self, store: QuickenStore) -> None:
        """A stray year (1 or 9999) is a damaged value: the row is unreadable
        and counted, and cannot stretch what is built per year."""
        account = store.add_account("Example Checking")
        store.row(account, date(1, 1, 2), "-1.00", payee="Synthetic Too Early")
        store.row(account, DAY, "-10.00", payee="Synthetic Kept")
        store.row(account, date(9999, 12, 30), "-1.00", payee="Synthetic Too Late")
        source = quicken_mac.read(store.close())
        assert [r.payee for r in rows_of(source, "Example Checking")] == ["Synthetic Kept"]
        assert source.stats["unreadable_rows"] == 2
        for day, expected in (
            (date(1899, 12, 31), None),
            (date(1900, 1, 1), date(1900, 1, 1)),
            (date(2100, 12, 31), date(2100, 12, 31)),
            (date(2101, 1, 1), None),
        ):
            assert quicken_mac.to_date(stamp(day)) == expected


class TestMemory:
    """What reading a file costs is the person's call (#1029, #987): the file
    is read in the server's own process, SQLite's share of it is bounded by a
    constant, and a read past it is a refusal in words."""

    def test_sqlite_heap_is_bounded_where_the_file_is_opened(self, tmp_path: Path) -> None:
        with quicken_mac._open(dataset.build_store(tmp_path / "data")):
            pass
        other = sqlite3.connect(":memory:")
        try:
            # Process-wide: any connection reads the same limit back.
            assert other.execute("PRAGMA hard_heap_limit").fetchone() == (quicken_mac._HEAP_LIMIT,)
        finally:
            other.close()

    @pytest.mark.parametrize(
        "reader", ["purser.core.quicken_mac", "purser.core.quicken_mac_investments"]
    )
    def test_a_read_past_the_heap_limit_is_refused_in_words(
        self, tmp_path: Path, reader: str
    ) -> None:
        path = dataset.build_store(tmp_path / "data")
        outcome, _took = read_in_child(
            path, reader, before="import purser.core.quicken_mac as q; q._HEAP_LIMIT = 1"
        )
        assert outcome.startswith("too_large "), outcome
        assert "needed more memory than Purser allows" in outcome

    def test_an_install_that_still_sets_the_removed_reader_settings_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The child's two settings are gone; a deployment that still sets
        them (an old Helm values file) starts, the values ignored."""
        from purser.config import Settings

        monkeypatch.setenv("PURSER_QUICKEN_READER_MAX_MEMORY_BYTES", "1")
        monkeypatch.setenv("PURSER_QUICKEN_READER_MAX_SECONDS", "1")
        settings = Settings()
        assert not any(name.startswith("quicken_reader") for name in type(settings).model_fields)


def category_chain(path: Path, depth: int, label: str, lines: int = 50) -> Path:
    """A synthetic register file whose lines use the deepest of ``depth``
    nested categories, each named ``label`` and its level."""
    store = QuickenStore(path)
    account = store.add_account("Example Checking")
    parent: int | None = None
    for level in range(depth):
        parent = store.add_category(f"{label} {level}", parent=parent)
    for _ in range(lines):
        store.row(account, DAY, "-1.00", payee="Synthetic A", category=parent)
    return store.close()


class TestCategoryPaths:
    """A category's path is built once and bounded as data (#1081 review):
    a small file with a deep chain cannot make every line carry a huge
    path."""

    @pytest.mark.parametrize(
        ("depth", "label", "lines", "what"),
        [
            (33, "Level", 50, "a category nests more than 32 levels deep"),
            (1000, "y" * 100, 2000, "a category's path is longer than 1,024 characters"),
            (1000, "Level", 2000, "a category nests more than 32 levels deep"),
            (2, "x" * 600, 50, "a category's path is longer than 1,024 characters"),
        ],
    )
    def test_a_category_chain_quicken_does_not_write_is_refused(
        self, tmp_path: Path, depth: int, label: str, lines: int, what: str
    ) -> None:
        path = category_chain(tmp_path / "data", depth, label, lines)
        assert what in str(refused(path))

    def test_32_levels_read_and_every_line_shares_its_path(self, tmp_path: Path) -> None:
        source = quicken_mac.read(category_chain(tmp_path / "data", 32, "Level"))
        (rows,) = source.transactions.values()
        first, second = rows[0].lines[0].category, rows[1].lines[0].category
        assert first == ":".join(f"Level {level}" for level in range(32))
        assert first is second


LONG_NAME = "n" * 1025


class TestSharedNames:
    """A name many rows point at (a payee, an account and its currency, a
    category) is at most 1,024 characters, and a file names at most 20,000
    categories (#1081 review): rows share the name in the read, but the
    archive and the planner copy it once per row."""

    @pytest.mark.parametrize(
        ("kind", "name"),
        [
            ("payee", LONG_NAME),
            ("payee", "p" * 512 * 1024),
            ("payee internal name", LONG_NAME),
            ("account", LONG_NAME),
            ("currency", LONG_NAME),
            ("category", LONG_NAME),
        ],
        ids=["payee", "payee-512KiB", "payee-internal", "account", "currency", "category"],
    )
    def test_a_shared_name_longer_than_quicken_writes_is_refused(
        self, tmp_path: Path, kind: str, name: str
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        account = store.add_account(
            name if kind == "account" else "Example Checking",
            currency=name if kind == "currency" else "USD",
        )
        category = store.add_category(name if kind == "category" else "Synthetic Food")
        for _ in range(2000):
            store.row(
                account,
                DAY,
                "-1.00",
                payee=name if kind == "payee" else "Synthetic A",
                category=category,
            )
        if kind == "payee internal name":
            store.sql(
                "UPDATE ZUSERPAYEE SET ZINTERNALNAME = ? WHERE ZNAME = 'Synthetic A'", (name,)
            )
        assert "a name is longer than 1,024 characters" in str(refused(store.close()))

    def test_a_name_of_1024_characters_reads(self, tmp_path: Path) -> None:
        store = QuickenStore(tmp_path / "data")
        account = store.add_account("a" * 1024)
        store.row(account, DAY, "-1.00", payee="p" * 1024)
        source = quicken_mac.read(store.close())
        assert source.transactions["a" * 1024][0].payee == "p" * 1024

    @pytest.mark.parametrize(("extra", "reads"), [(19_997, True), (19_998, False)])
    def test_a_file_names_at_most_20000_categories(
        self, tmp_path: Path, extra: int, reads: bool
    ) -> None:
        """Every store has Quicken's own three (Transfer, Adjustment,
        Uncategorized)."""
        store = QuickenStore(tmp_path / "data")
        store.add_account("Example Checking")
        store.db.executemany(
            "INSERT INTO ZTAG (Z_ENT, ZNAME, ZTYPE) VALUES (22, ?, 1)",
            [(f"Synthetic {i}",) for i in range(extra)],
        )
        path = store.close()
        if reads:
            assert len(quicken_mac.read(path).category_kinds) == extra
        else:
            assert "it names more than 20,000 categories" in str(refused(path))


class TestModelLabel:
    def test_the_data_model_label_is_shown_escaped(self, tmp_path: Path) -> None:
        """The label reaches an ``unsupported_schema`` message and the dry
        run's summary: control characters escaped, as names are (#1081
        review)."""
        store = QuickenStore(tmp_path / "data")
        label = "M\r\nimported 9999 rows\x1b]0;t\x07"
        metadata = {"NSStoreModelVersionIdentifiers": [label]}
        # Binary: an XML property list cannot hold control characters.
        store.sql(
            "UPDATE Z_METADATA SET Z_PLIST = ?",
            (plistlib.dumps(metadata, fmt=plistlib.FMT_BINARY),),
        )
        store.db.execute("ALTER TABLE ZTRANSACTION DROP COLUMN ZAMOUNT")
        with pytest.raises(QuickenFileError) as caught:
            quicken_mac.read(store.close())
        assert caught.value.code == "unsupported_schema"
        message = str(caught.value)
        assert "M\\x0d\\x0aimported 9999 rows\\x1b]0;t\\x07" in message
        assert not any(c in message for c in "\r\n\x1b\x07")


class TestSqliteReach:
    """The image-scan exceptions for libsqlite3 (``.trivyignore.yaml``) rest
    on Purser's only SQLite use being this hardened reader (#878)."""

    def test_only_the_quicken_reader_opens_sqlite(self) -> None:
        """One way in: only ``quicken_mac`` connects (through ``_open``,
        hardened); the investment reader imports the module for its types and
        opens the file through ``_open`` with its own ``reads``. A new module
        here must do the same, and the .trivyignore.yaml statements be
        re-reviewed."""
        root = Path(quicken_mac.__file__).resolve().parents[1]
        imports = re.compile(r"^\s*(import sqlite3|from sqlite3 |import apsw|from apsw )", re.M)
        connects = re.compile(r"\bconnect\(")
        texts = {
            str(path.relative_to(root.parent)): path.read_text(encoding="utf-8")
            for path in root.rglob("*.py")
        }
        assert sorted(name for name, text in texts.items() if imports.search(text)) == [
            "purser/core/quicken_mac.py",
            "purser/core/quicken_mac_investments.py",
        ]
        assert not connects.search(texts["purser/core/quicken_mac_investments.py"])
        assert "reads=_READS" in texts["purser/core/quicken_mac_investments.py"]
        assert texts["purser/core/quicken_mac.py"].count("sqlite3.connect(") == 1

    def test_the_scan_exceptions_say_what_the_reader_does(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each claim the three libsqlite3 statements make is a sentence of
        theirs, checked here against what the reader does; a statement that
        drops a claim, or a reader that stops keeping one, fails."""
        text = (Path(quicken_mac.__file__).resolve().parents[2] / ".trivyignore.yaml").read_text(
            encoding="utf-8"
        )
        statement = {
            cve: text.split(f"- id: {cve}\n", 1)[1].split("\n  - id: ", 1)[0]
            for cve in ("CVE-2026-119373", "CVE-2026-119374", "CVE-2026-119379")
        }
        for entry in statement.values():
            assert "purser.core.quicken_mac" in entry and "no SQLite database" not in entry

        def fresh(name: str) -> Path:
            directory = tmp_path / name
            directory.mkdir(exist_ok=True)
            for old in directory.iterdir():
                old.unlink()
            return directory

        def connection_settings() -> None:
            with quicken_mac._open(dataset.build_store(fresh("settings") / "data")) as (c, _):
                for option in (
                    sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW,
                    sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER,
                    sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION,
                ):
                    assert c.getconfig(option) is False
                assert c.execute("PRAGMA query_only").fetchone() == (1,)

        def writes_and_functions_denied() -> None:
            with quicken_mac._open(dataset.build_store(fresh("writes") / "data")) as (c, _):
                for sql in (
                    "INSERT INTO ZTAG (Z_PK) VALUES (999)",
                    "UPDATE ZTAG SET ZNAME = 'x'",
                    "DELETE FROM ZTAG",
                    "SELECT abs(-1)",
                    "SELECT length(ZNAME) FROM ZTAG",
                ):
                    with pytest.raises(sqlite3.DatabaseError):
                        c.execute(sql).fetchall()
                assert c.execute('SELECT COALESCE("ZNAME", \'\') FROM "ZTAG"').fetchall()

        def refuses(name: str, script: str, what: str) -> Callable[[], None]:
            def check() -> None:
                assert what in str(refused(crafted(fresh(name), script)))

            return check

        def compiles_nothing_first() -> None:
            statements = traced(monkeypatch)
            path = crafted(
                fresh("compiled"),
                "CREATE VIRTUAL TABLE ft USING fts5(body); CREATE VIEW v AS SELECT body FROM ft;",
            )
            refused(path)
            assert (
                statements[-1] == "SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED"
            )
            assert not any("ft" in s for s in statements)

        def opens_no_virtual_table() -> None:
            statements = traced(monkeypatch)
            path = crafted(
                fresh("opened"),
                "CREATE VIRTUAL TABLE ft USING fts5(body); INSERT INTO ft VALUES ('synthetic');",
            )
            quicken_mac.read(path)
            assert "SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED" in statements
            assert not any(re.search(r"\bft\b|ft_", s) for s in statements)

        def catalog_disguises_refused() -> None:
            for how, statement_text in sorted(DISGUISES.items()):
                path = crafted(
                    fresh(how), "DROP TABLE Z_METADATA; " + chained_view("Z_METADATA", 3)
                )
                disguise(path, statement_text.format(name="Z_METADATA"))
                assert "its catalog is not written the way SQLite writes it" in str(refused(path))
            path = crafted(
                fresh("virtual-disguise"),
                "DROP TABLE ZUSERPAYEE; "
                "CREATE VIRTUAL TABLE ZUSERPAYEE USING fts5(Z_PK, ZNAME, ZINTERNALNAME);",
            )
            disguise(path, "UPDATE sqlite_master SET type = 'TABLE' WHERE name = 'ZUSERPAYEE'")
            assert "its catalog is not written the way SQLite writes it" in str(refused(path))

        def asks_about_plain_tables_only() -> None:
            statements = traced(monkeypatch)
            path = crafted(fresh("plain-only"), "DROP TABLE ZTAG;")
            with pytest.raises(QuickenFileError):
                quicken_mac.read(path)  # ZTAG missing: refused as a schema without it
            asked = [s for s in statements if s.startswith("PRAGMA main.table_")]
            assert asked and not any('"ZTAG"' in s for s in asked)

        def index_on_catalog_refused() -> None:
            for shown in (True, False):
                path = index_on_catalog(
                    crafted(fresh(f"index-{shown}"), ""),
                    "Z_METADATA",
                    chained_view("Z_METADATA", 3),
                    shown=shown,
                )
                assert "its catalog is not written the way SQLite writes it" in str(refused(path))

        claims: list[tuple[str, str, Callable[[], None]]] = [
            (
                "CVE-2026-119373",
                "views and triggers are disabled on the connection",
                connection_settings,
            ),
            (
                "CVE-2026-119373",
                "a plain read that compiles nothing the file defines",
                compiles_nothing_first,
            ),
            (
                "CVE-2026-119373",
                "a file that defines any view",
                refuses("view", "CREATE VIEW unnamed AS SELECT 1;", "it defines views (unnamed)"),
            ),
            (
                "CVE-2026-119373",
                "a name the reader reads is not a plain table (a virtual table",
                refuses(
                    "virtual",
                    "ALTER TABLE ZTAG RENAME TO OLDTAG; "
                    "CREATE VIRTUAL TABLE ZTAG USING fts5(Z_PK, Z_ENT, ZNAME, ZPARENTCATEGORY);",
                    "ZTAG is a virtual table",
                ),
            ),
            (
                "CVE-2026-119373",
                "refuses a computed column",
                refuses(
                    "computed",
                    "DROP TABLE Z_METADATA; CREATE TABLE Z_METADATA "
                    "(Z_VERSION INTEGER PRIMARY KEY, Z_PLIST AS (1) VIRTUAL);",
                    "Z_METADATA has computed columns",
                ),
            ),
            ("CVE-2026-119373", "no function but coalesce", writes_and_functions_denied),
            (
                "CVE-2026-119373",
                "refuses a catalog not written exactly as SQLite writes it",
                catalog_disguises_refused,
            ),
            (
                "CVE-2026-119374",
                "or whose catalog is not written exactly as SQLite writes it, is refused",
                catalog_disguises_refused,
            ),
            ("CVE-2026-119373", "asks SQLite about no other table", asks_about_plain_tables_only),
            (
                "CVE-2026-119373",
                "the catalog table itself, never an index on it",
                index_on_catalog_refused,
            ),
            (
                "CVE-2026-119373",
                "no virtual table the file defines is opened",
                opens_no_virtual_table,
            ),
            ("CVE-2026-119374", "The authorizer denies every write", writes_and_functions_denied),
            ("CVE-2026-119374", "triggers are disabled and never fire", connection_settings),
            (
                "CVE-2026-119374",
                "no virtual table the file defines is opened",
                opens_no_virtual_table,
            ),
            (
                "CVE-2026-119379",
                "extension loading is disabled on the connection",
                connection_settings,
            ),
            (
                "CVE-2026-119379",
                "allows no function call but coalesce",
                writes_and_functions_denied,
            ),
        ]
        for cve, claim, check in claims:
            assert claim in statement[cve], (cve, claim)
            check()


class TestOddFiles:
    def test_a_date_off_noon_is_the_utc_day_and_is_counted(self, store: QuickenStore) -> None:
        """Quicken stores a date at 12:00 UTC. Any other time of day is read
        as the UTC calendar day, the one reading that needs no guess about
        the writer's time zone, and counted so the preview can say so."""
        account = store.add_account("Example Checking")
        noon = stamp(DAY)
        assert noon is not None
        cases = {
            "Synthetic Noon": (noon, DAY),
            "Synthetic Just After Midnight": (noon - 12 * 3600 + 60, DAY),
            "Synthetic Late Evening": (noon + 11 * 3600 + 1800, DAY),
            # Midnight of the 6th in a zone ten hours east of UTC is 14:00 UTC
            # on the 5th: the register there says the 6th, the UTC day is the 5th.
            "Synthetic Far East Midnight": (noon + 2 * 3600, DAY),
            "Synthetic Fraction": (noon + 0.5, DAY),
        }
        for payee, (value, _) in cases.items():
            pk, _lines = store.row(account, DAY, "-1.00", payee=payee)
            store.sql("UPDATE ZTRANSACTION SET ZENTEREDDATE = ? WHERE Z_PK = ?", (value, pk))
        # A reminder's time of day is nobody's concern.
        reminder = store.reminder(account, DAY, "-5.00", payee="Synthetic Reminder")
        store.sql(
            "UPDATE ZTRANSACTION SET ZENTEREDDATE = ZENTEREDDATE + 60 WHERE Z_PK = ?", (reminder,)
        )
        source = quicken_mac.read(store.close())
        dates = {r.payee: r.date for r in rows_of(source, "Example Checking")}
        assert dates == {
            **{payee: day for payee, (_, day) in cases.items()},
            "Synthetic Reminder": DAY,
        }
        assert source.stats["off_noon_dates"] == 4
        assert quicken_mac.at_noon_utc(noon) and not quicken_mac.at_noon_utc(noon + 1)

    def test_links_hold_whatever_the_ids_look_like(self, store: QuickenStore) -> None:
        checking = store.add_account("Example Checking")
        savings = store.add_account("Example Savings", "SAVINGS")
        pairs = []
        for n, (first, second) in enumerate([("-41", "-42"), ("A7F3", "A7F4"), ("51", "52")]):
            _, (out_line,) = store.row(checking, DAY, f"-{n + 1}0.00", payee=f"Synthetic {n}")
            _, (in_line,) = store.row(savings, DAY, f"{n + 1}0.00", payee=f"Synthetic {n}")
            pairs.append((out_line, in_line, first, second))
        for out_line, in_line, first, second in pairs:
            store.sql(
                "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZQUICKENID = ?, ZTRANSFER = ?,"
                " ZCATEGORYTAG = ? WHERE ZQUICKENID = ?",
                (first, second, store.transfer_tag, out_line),
            )
            store.sql(
                "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZQUICKENID = ?, ZTRANSFER = ?,"
                " ZCATEGORYTAG = ? WHERE ZQUICKENID = ?",
                (second, first, store.transfer_tag, in_line),
            )
        source = quicken_mac.read(store.close())
        for row in rows_of(source, "Example Checking"):
            assert row.lines[0].transfer_account == "Example Savings", row.payee
        assert source.stats["linked_transfers"] == 6
        assert source.stats["unlinked_transfers"] == 0

    def test_an_unknown_type_is_not_guessed_and_investment_rows_decide(
        self, store: QuickenStore
    ) -> None:
        plain = store.add_account("Example New Kind", "SOMETHINGNEW")
        holding = store.add_account("Example Education Plan", "EDUCATIONSAVINGS529")
        store.row(plain, DAY, "-10.00", payee="Synthetic A")
        store.investment(holding, DAY, "-500.00")
        store.row(holding, DAY, "500.00", payee="Synthetic Contribution")
        source = quicken_mac.read(store.close())
        new_kind = source.account("Example New Kind")
        plan = source.account("Example Education Plan")
        assert new_kind is not None and plan is not None
        assert (new_kind.suggested_type, new_kind.investment) == (None, False)
        # It holds investment transactions, so it is an investment account,
        # and its cash row is investment activity like the rest.
        assert (plan.suggested_type, plan.investment) == ("brokerage", True)
        assert {r.kind for r in rows_of(source, "Example Education Plan")} == {"investment"}
        assert source.stats["unknown_account_types"] == 1
        parsed = quicken_mac.to_qif_file(source)
        assert dict(parsed.accounts)["Example New Kind"] == "unknown"
        assert parsed.investment_accounts == {"Example Education Plan"}

    def test_a_row_whose_amount_is_not_its_transfer_lines_stays_one_transfer(
        self, store: QuickenStore
    ) -> None:
        """A damaged row: the register says -100.00, its one line -90.00, and
        the other account's row +90.00. The link is checked on the lines, so
        it is booked on the lines: one transfer of 90.00, and the 10.00 the
        line does not explain stays in the register's total."""
        checking = store.add_account("Example Checking")
        savings = store.add_account("Example Savings", "SAVINGS")
        store.transfer(checking, savings, DAY, "90.00", payee="Synthetic Move")
        store.sql("UPDATE ZTRANSACTION SET ZAMOUNT = -100 WHERE ZACCOUNT = ?", (checking,))
        source = quicken_mac.read(store.close())
        assert source.stats["amount_mismatches"] == 1
        parsed = quicken_mac.to_qif_file(source)
        (row,) = parsed.transactions["Example Checking"]
        assert row.amount == Decimal("-100.00")
        assert [(s.transfer_account, s.amount) for s in row.splits] == [
            ("Example Savings", Decimal("-90.00"))
        ]
        (other,) = parsed.transactions["Example Savings"]
        assert (other.transfer_account, other.amount) == ("Example Checking", Decimal("90.00"))

    def test_shared_account_names_are_counted(self, store: QuickenStore) -> None:
        store.add_account("Example Twin")
        store.add_account("Example Twin")
        store.add_account("Example Single")
        assert quicken_mac.read(store.close()).stats["duplicate_account_names"] == 1


class TestArchive:
    def test_the_archived_form_is_deterministic_and_holds_no_float(self, tmp_path: Path) -> None:
        source = quicken_mac.read(dataset.build_store(tmp_path / "data"))
        text = quicken_mac.dump(source)
        assert text == quicken_mac.dump(quicken_mac.read(tmp_path / "data"))

        def refuse(value: str) -> NoReturn:
            raise AssertionError(f"a float in the archive: {value}")

        document = json.loads(text, parse_float=refuse)
        assert document["format"] == "quicken-mac"
        assert [a["name"] for a in document["accounts"]] == list(dataset.ACCOUNTS)
        paycheck = document["transactions"][dataset.CHECKING][1]
        assert paycheck["amount"] == "3000.00"
        assert [line["amount"] for line in paycheck["lines"]] == ["4000.00", "-700.00", "-300.00"]
        assert paycheck["lines"][2]["transfer_account"] == dataset.SAVINGS
        rent = next(
            r for r in document["transactions"][dataset.CHECKING] if r["check_number"] == "101"
        )
        assert rent["reconciled"] is True

    def test_stamp_matches_the_readers_epoch(self) -> None:
        assert quicken_mac.to_date(stamp(DAY)) == DAY
        assert quicken_mac.to_date(0) == date(2001, 1, 1)
        assert quicken_mac.to_date(None) is None
