"""Quicken for Mac data-file import (issue #810): the data file through the
planner QIF and CSV share. One synthetic dataset (``tests.quicken_dataset``)
is built as a data file, as QIF and as the Quicken CSV layout, so the
comparisons below are between real imports of each form."""

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from purser.core import qif as core_qif
from purser.core import quicken_mac
from tests import quicken_dataset as dataset
from tests import test_feed
from tests.conftest import ADMIN_SETUP, reset_db, today
from tests.quicken_dataset import ACCOUNT_MAP, CARD, CHECKING, OLD_CARD, SAVINGS
from tests.quicken_store import CLEARED, RECONCILED, UNCLEARED, Line, QuickenStore

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def post(
    client: TestClient,
    path: Path,
    request: dict[str, Any] | None = None,
    *,
    preview: bool = False,
    headers: dict[str, str] | None = None,
) -> Any:
    """POST the data file as the routes take it: multipart, the options as
    JSON text in ``request``."""
    with path.open("rb") as handle:
        return client.post(
            "/import/quicken/preview" if preview else "/import/quicken",
            files={"file": ("data", handle, "application/octet-stream")},
            data={"request": json.dumps(request or {})},
            headers=headers,
        )


def ok(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def create_accounts(client: TestClient) -> None:
    for name, (_, _, purser_type, path, _) in dataset.ACCOUNTS.items():
        resp = client.post("/accounts", json={"name": name, "type": purser_type, "path": path})
        assert resp.status_code == 201, resp.text


def fresh(client: TestClient, engine: Engine) -> None:
    """A pristine instance with the dataset's four accounts, mid-test."""
    reset_db(engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
    create_accounts(client)


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    create_accounts(admin_client)
    return admin_client


@pytest.fixture
def data_file(tmp_path: Path) -> Path:
    return dataset.build_store(tmp_path / "data")


def ledger(engine: Engine) -> list[tuple[Any, ...]]:
    """Every live transaction as (content hash, date, status, postings): the
    identity an import gave it and exactly what it booked."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT t.content_hash, t.date, t.status,"
                " string_agg(a.path::text || '=' || p.amount::text, ' ' ORDER BY a.path::text,"
                " p.amount) FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                " JOIN accounts a ON a.id = p.account_id WHERE t.status <> 'void'"
                " GROUP BY t.id ORDER BY 1, 2, 4"
            )
        ).all()
    return [tuple(row) for row in rows]


def balances(client: TestClient) -> dict[str, Decimal]:
    accounts = client.get(
        "/accounts", params={"include_balances": True, "include_closed": True}
    ).json()
    return {a["path"]: Decimal(a["balance"]) for a in accounts if a.get("balance") is not None}


def transaction_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM transactions")).scalar_one())


def _disguised(directory: Path) -> Path:
    """A synthetic data file whose metadata table is a view: the reader must
    refuse it, without running it (#878)."""
    directory.mkdir(parents=True, exist_ok=True)
    store = QuickenStore(directory / "data")
    store.add_account(CHECKING)
    store.sql("DROP TABLE Z_METADATA")
    store.sql("CREATE VIEW Z_METADATA AS SELECT NULL AS Z_PLIST")
    return store.close()


CREATED = ("imported", "transfers_created", "opening_balances", "one_leg_transfers", "promoted")


def nothing_created(stats: dict[str, Any]) -> bool:
    return all(stats[key] == 0 for key in CREATED)


# ---------------------------------------------------------------------------
# The data file imports as its text export does
# ---------------------------------------------------------------------------


class TestSameAsTheTextExport:
    def test_the_data_file_and_its_qif_form_produce_the_same_ledger(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        """Acceptance: preview and commit from the data file produce the same
        rows, splits and transfers as the QIF form of the same history, with
        the same content hashes."""
        request = {"account_map": ACCOUNT_MAP}
        qif = {"content": dataset.as_qif(), "account_map": ACCOUNT_MAP}

        qif_preview = ok(seeded.post("/import/qif/preview", json=qif))
        qif_stats = ok(seeded.post("/import/qif", json=qif))
        from_qif = ledger(migrated_engine)
        qif_balances = balances(seeded)

        fresh(seeded, migrated_engine)
        preview = ok(post(seeded, data_file, request, preview=True))
        stats = ok(post(seeded, data_file, request))
        from_file = ledger(migrated_engine)

        assert from_file == from_qif
        assert len(from_file) == 17
        assert balances(seeded) == qif_balances
        for name in dataset.ACCOUNTS:
            ours = next(a for a in preview["accounts"] if a["name"] == name)
            theirs = next(a for a in qif_preview["accounts"] if a["name"] == name)
            assert ours["counts"] == theirs["counts"], name
            # The preview is an exact dry run of the commit.
            assert stats["per_account"][name] == ours["counts"], name
        for key in (*CREATED, "skipped_zero_amount", "uncleared", "split_transfers"):
            assert stats[key] == qif_stats[key], key
        assert sorted(preview["categories"]) == sorted(qif_preview["categories"])

    def test_importing_the_qif_form_then_the_data_file_creates_nothing(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        ok(
            seeded.post(
                "/import/qif", json={"content": dataset.as_qif(), "account_map": ACCOUNT_MAP}
            )
        )
        before = ledger(migrated_engine)
        stats = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        assert nothing_created(stats), stats
        assert stats["skipped"] == 20  # every non-zero row, found by its hash
        assert ledger(migrated_engine) == before

    def test_importing_the_csv_export_then_the_data_file_creates_nothing(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        """The import a Quicken for Mac user most likely already has came from
        its CSV export: one row per register row, a split as its total, an
        opening balance as an ordinary row. The data file dedups against all
        of it, the split's transfer line included."""
        csv = ok(
            seeded.post(
                "/import/csv", json={"content": dataset.as_csv(), "account_map": ACCOUNT_MAP}
            )
        )
        assert csv["imported"] > 0
        before = ledger(migrated_engine)
        count = transaction_count(migrated_engine)

        preview = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}, preview=True))
        assert sum(a["counts"]["would_import"] for a in preview["accounts"]) == 0
        stats = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        assert nothing_created(stats), stats
        assert ledger(migrated_engine) == before
        assert transaction_count(migrated_engine) == count

    def test_csv_then_data_file_with_no_payee_and_a_line_to_an_account_left_out(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Two cases the dataset above does not hold: a row with neither payee
        nor memo (its hash carries the import's fallback text, CSV's), and a
        split whose transfer line goes to an account the import leaves out. The
        CSV row holds the whole split; the line is not booked a second time."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        retirement = store.add_account("Example Retirement Plan", "DEFERREDCOMPRETIREMENT401K")
        salary = store.add_category("Salary", kind="income")
        day = date(2024, 2, 15)
        store.row(checking, day, "-25.00", status=CLEARED)
        _, (_, out_line) = store.row(
            checking,
            day,
            "900.00",
            payee="Synthetic Employer",
            status=CLEARED,
            lines=[Line("1000.00", salary), Line("-100.00")],
        )
        _, (in_line,) = store.row(retirement, day, "100.00", payee="Synthetic Employer")
        store.link(out_line, in_line)
        path = store.close()
        csv = (
            "Date,Payee,Amount,Category,Memo,Account,Clr\n"
            f"{day.isoformat()},,-25.00,,,{CHECKING},c\n"
            f"{day.isoformat()},Synthetic Employer,900.00,Split,,{CHECKING},c\n"
        )
        admin_client.post(
            "/accounts", json={"name": CHECKING, "type": "checking", "path": "assets.checking"}
        )
        mapping = {CHECKING: "assets.checking"}
        ok(admin_client.post("/import/csv", json={"content": csv, "account_map": mapping}))
        before = ledger(migrated_engine)
        assert balances(admin_client)["assets.checking"] == Decimal("875.00")

        stats = ok(post(admin_client, path, {"account_map": mapping}))
        assert nothing_created(stats), stats
        assert ledger(migrated_engine) == before
        assert balances(admin_client)["assets.checking"] == Decimal("875.00")

    def test_a_split_held_whole_never_books_its_transfer_lines_again(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The ledger holds two split rows whole, from a CSV of checking alone:
        a paycheck with a line to savings, and a move that is nothing but two
        transfer lines. Importing the data file adds nothing to checking;
        savings, new to the ledger, gets its own side of each."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        card = store.add_account(CARD, "CREDITCARD")
        salary = store.add_category("Salary", kind="income")
        day = date(2024, 2, 15)
        _, (_, pay_out) = store.row(
            checking,
            day,
            "900.00",
            payee="Synthetic Employer",
            lines=[Line("1000.00", salary), Line("-100.00")],
        )
        _, (pay_in,) = store.row(savings, day, "100.00", payee="Synthetic Employer")
        store.link(pay_out, pay_in)
        _, (to_savings, to_card) = store.row(
            checking,
            day,
            "-70.00",
            payee="Synthetic Sweep",
            lines=[Line("-50.00"), Line("-20.00")],
        )
        _, (sweep_in,) = store.row(savings, day, "50.00", payee="Synthetic Sweep")
        _, (card_in,) = store.row(card, day, "20.00", payee="Synthetic Sweep")
        store.link(to_savings, sweep_in)
        store.link(to_card, card_in)
        path = store.close()

        csv = (
            "Date,Payee,Amount,Category,Memo,Account,Clr\n"
            f"{day.isoformat()},Synthetic Employer,900.00,Split,,{CHECKING},R\n"
            f"{day.isoformat()},Synthetic Sweep,-70.00,Split,,{CHECKING},R\n"
        )
        admin_client.post(
            "/accounts", json={"name": CHECKING, "type": "checking", "path": "assets.checking"}
        )
        ok(
            admin_client.post(
                "/import/csv",
                json={"content": csv, "account_map": {CHECKING: "assets.checking"}},
            )
        )
        request = {
            "account_map": {
                CHECKING: "assets.checking",
                SAVINGS: {"create": {}},
                CARD: {"create": {}},
            }
        }
        preview = ok(post(admin_client, path, request, preview=True))
        stats = ok(post(admin_client, path, request))
        assert stats["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}
        assert (stats["imported"], stats["transfers_created"]) == (0, 0)
        assert stats["one_leg_transfers"] == 3  # savings twice, the card once
        assert balances(admin_client) == {
            "assets.checking": Decimal("830.00"),  # exactly what the CSV left
            "assets.example_bank_savings": Decimal("150.00"),
            "liabilities.example_card": Decimal("20.00"),
        }
        report = {r["file_account"]: r["status"] for r in stats["reconciliation"]}
        assert report == {CHECKING: "matches", SAVINGS: "matches", CARD: "matches"}
        # And again: nothing.
        again = {
            "account_map": {
                CHECKING: "assets.checking",
                SAVINGS: "assets.example_bank_savings",
                CARD: "liabilities.example_card",
            }
        }
        assert nothing_created(ok(post(admin_client, path, again)))

    def test_the_same_request_twice_creates_nothing(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        first = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        assert first["imported"] > 0
        before = ledger(migrated_engine)
        again = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        assert nothing_created(again), again
        assert ledger(migrated_engine) == before


# ---------------------------------------------------------------------------
# Category overrides (issue #812): the same planner, so the same decisions
# ---------------------------------------------------------------------------


def category_legs(engine: Engine) -> list[tuple[Any, ...]]:
    """Every category leg the ledger holds, as (transaction hash, category
    path, amount): where each row and each split line was filed."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT t.content_hash, a.path::text, p.amount::text FROM postings p"
                " JOIN transactions t ON t.id = p.transaction_id"
                " JOIN accounts a ON a.id = p.account_id"
                " WHERE a.is_virtual AND t.status <> 'void' ORDER BY 1, 2, 3"
            )
        ).all()
    return [tuple(row) for row in rows]


class TestCategoryOverrides:
    OVERRIDES: list[dict[str, Any]] = [  # noqa: RUF012 - read-only test data
        # A flat row: the grocer's card purchases go to a category of their own.
        {
            "payee": {"mode": "contains", "text": "synthetic grocer"},
            "file_account": CARD,
            "category": "expenses.food.card_groceries",
            "note": "card groceries apart",
        },
        # A split line: the paycheck's tax line, by its own category and sign.
        {
            "payee": {"mode": "prefix", "text": "synthetic employer"},
            "file_categories": ["Taxes:Federal"],
            "direction": "debit",
            "category": "expenses.taxes.withholding",
        },
        # A row the file left without a category, asked for with null.
        {
            "payee": {"mode": "equals", "text": "synthetic hardware"},
            "file_categories": [None],
            "category": "expenses.home.repairs",
        },
        # Opening balances and transfers are out of reach.
        {"payee": {"mode": "contains", "text": "opening balance"}, "category": "expenses.never"},
        {"payee": {"mode": "contains", "text": "card payment"}, "category": "expenses.never"},
    ]

    def test_an_override_decides_a_data_file_row_and_split_line_as_it_does_from_text(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        """One request, three forms of one history. The CSV layout has one row
        per register row, so it shows the flat rows; QIF carries split lines
        too, so it shows the split line."""
        keys = ("category_overrides", "category_overrides_unmatched", "category_summary")
        request = {"account_map": ACCOUNT_MAP, "category_overrides": self.OVERRIDES}
        qif = {"content": dataset.as_qif(), **request}
        csv = {"content": dataset.as_csv(), **request}

        qif_preview = ok(seeded.post("/import/qif/preview", json=qif))
        csv_preview = ok(seeded.post("/import/csv/preview", json=csv))
        preview = ok(post(seeded, data_file, request, preview=True))
        for key in keys:
            assert preview[key] == qif_preview[key], key
        report = {entry["index"]: entry for entry in preview["category_overrides"]}
        assert (report[0]["rows"], report[0]["amount"]) == (1, "-60.00")
        assert (report[1]["rows"], report[1]["lines"], report[1]["amount"]) == (1, 1, "-700.00")
        assert (report[2]["rows"], report[2]["amount"]) == (1, "-190.00")
        assert preview["category_overrides_unmatched"] == [3, 4]
        # The flat rows decide alike from CSV; its split row has no lines.
        csv_report = {entry["index"]: entry for entry in csv_preview["category_overrides"]}
        assert csv_report[0] == report[0] and csv_report[2] == report[2]
        assert csv_report[1]["rows"] == 0

        stats = ok(post(seeded, data_file, request))
        assert stats["category_overrides"] == preview["category_overrides"]
        from_file = category_legs(migrated_engine)
        paths = {path for _, path, _ in from_file}
        assert {
            "expenses.food.card_groceries",
            "expenses.taxes.withholding",
            "expenses.home.repairs",
        } <= paths
        assert "expenses.never" not in paths and "expenses.taxes.federal" not in paths
        # The checking grocer rows kept the file's category.
        assert sum(path == "expenses.food.groceries" for _, path, _ in from_file) == 2

        fresh(seeded, migrated_engine)
        qif_stats = ok(seeded.post("/import/qif", json=qif))
        assert qif_stats["category_overrides"] == stats["category_overrides"]
        assert category_legs(migrated_engine) == from_file

        fresh(seeded, migrated_engine)
        ok(seeded.post("/import/csv", json=csv))
        from_csv = {(h, path): amount for h, path, amount in category_legs(migrated_engine)}
        flat = {
            (h, path): amount
            for h, path, amount in from_file
            if path in ("expenses.food.card_groceries", "expenses.home.repairs")
        }
        assert flat and flat.items() <= from_csv.items()

    def test_the_category_details_point_at_the_summary_for_what_overrides_move(
        self, seeded: TestClient, data_file: Path
    ) -> None:
        request = {"account_map": ACCOUNT_MAP, "category_overrides": self.OVERRIDES[:1]}
        preview = ok(post(seeded, data_file, request, preview=True))
        # The file's own categorization: all three grocery lines.
        details = {c["name"]: c for c in preview["category_details"]}
        assert details["Food:Groceries"]["entries"] == 3
        # What the override moves away from it.
        summary = {row["file_category"]: row for row in preview["category_summary"]}
        groceries = summary["Food:Groceries"]
        assert (groceries["before"]["lines"], groceries["after"]["lines"]) == (3, 2)
        assert groceries["moved"] == [
            {"category": "expenses.food.card_groceries", "lines": 1, "amount": "-60.00"}
        ]

    def test_a_bad_override_is_refused_like_any_import(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        request = {
            "account_map": ACCOUNT_MAP,
            "category_overrides": [{"payee": {"mode": "contains", "text": "x"}, "catgory": "y"}],
        }
        for preview in (True, False):
            assert post(seeded, data_file, request, preview=preview).status_code == 422
        assert transaction_count(migrated_engine) == 0


# ---------------------------------------------------------------------------
# What lands, case by case
# ---------------------------------------------------------------------------


class TestWhatLands:
    def test_balances_opening_balances_and_statuses(
        self, seeded: TestClient, data_file: Path
    ) -> None:
        stats = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        # Three opening balances, booked against the system account a
        # starting balance uses, never as income (#860).
        assert stats["opening_balances"] == 3
        opening = seeded.get(
            "/transactions",
            params={"category": "equity.opening_balances", "include_collapsed": True},
        ).json()
        assert sorted(Decimal(t["amount"]) for t in opening["items"]) == [
            Decimal("-100.00"),
            Decimal("1000.00"),
            Decimal("2500.00"),
        ]
        assert {t["status"] for t in opening["items"]} == {"posted"}

        got = balances(seeded)
        # The uncleared check is expected, outside the balance: 3,249.57 + 40.
        assert got["assets.example_bank_checking"] == dataset.balance(
            CHECKING, date(2024, 12, 31)
        ) + Decimal("40.00")
        assert got["assets.example_bank_savings"] == Decimal("1801.50")
        assert got["liabilities.example_card"] == Decimal("0.00")
        assert got["liabilities.example_old_card"] == Decimal("0.00")

        # Cleared state: the one row Quicken marks uncleared lands expected.
        assert stats["uncleared"] == 1
        expected = seeded.get(
            "/transactions", params={"status": "expected", "include_collapsed": True}
        ).json()
        assert [(t["payee"], Decimal(t["amount"])) for t in expected["items"]] == [
            ("Synthetic Plumber", Decimal("-40.00"))
        ]
        # The zero-amount row is counted, never booked.
        assert stats["skipped_zero_amount"] == 1
        assert stats["per_account"][CHECKING]["skipped_zero_amount"] == 1

    def test_a_split_paycheck_with_a_transfer_line(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        stats = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        assert stats["split_transfers"] == 1
        booked = {row[3] for row in ledger(migrated_engine)}
        # One split transaction: the bank leg of 3,300 and its two categories.
        assert (
            "assets.example_bank_checking=3300.0000 expenses.taxes.federal=700.0000"
            " income.salary.gross=-4000.0000" in booked
        )
        # The transfer line is an ordinary transfer, paired with the savings row.
        assert (
            "assets.example_bank_checking=-300.0000 assets.example_bank_savings=300.0000" in booked
        )
        # Checking moved by exactly the paycheck's 3,000.
        day = date(2023, 1, 5).isoformat()
        with migrated_engine.connect() as conn:
            moved = conn.execute(
                text(
                    "SELECT sum(p.amount) FROM postings p JOIN transactions t"
                    " ON t.id = p.transaction_id JOIN accounts a ON a.id = p.account_id"
                    " WHERE a.path = 'assets.example_bank_checking' AND t.date = :day"
                ),
                {"day": day},
            ).scalar_one()
        assert moved == Decimal("3000.00")

    def test_a_transfer_across_a_cutoff_degrades_to_one_leg(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        """The 500 moved to savings on 2023-02-03: with a cutoff on savings
        the feed owns that side, so only the checking leg is imported."""
        request = {
            "account_map": ACCOUNT_MAP,
            "account_options": {SAVINGS: {"cutoff": "2023-02-01"}},
        }
        preview = ok(post(seeded, data_file, request, preview=True))
        counts = {a["name"]: a["counts"] for a in preview["accounts"]}
        assert counts[CHECKING]["one_leg_transfers"] == 1
        assert counts[SAVINGS]["skipped_cutoff"] == 2  # its leg and the year-end interest
        stats = ok(post(seeded, data_file, request))
        assert stats["one_leg_transfers"] == 1
        assert stats["per_account"] == counts
        booked = [row[3] for row in ledger(migrated_engine)]
        assert not any("=-500.0000 assets.example_bank_savings" in row for row in booked)
        assert sum("assets.example_bank_checking=-500.0000" in row for row in booked) == 1
        assert balances(seeded)["assets.example_bank_savings"] == Decimal("1300.00")

    def test_two_sides_dated_differently_are_one_transfer_on_the_earlier_date(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Quicken keeps each side of a transfer on its own bank's date. The
        link joins them: one transfer, not one per date."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        card = store.add_account(CARD, "CREDITCARD")
        store.transfer(
            checking,
            card,
            date(2023, 12, 30),
            "400.00",
            target_day=date(2024, 1, 2),
            payee="Card payment",
        )
        request = {"account_map": {CHECKING: {"create": {}}, CARD: {"create": {}}}}
        stats = ok(post(admin_client, store.close(), request))
        assert stats["transfers_created"] == 1
        rows = ledger(migrated_engine)
        assert [(row[1], row[3]) for row in rows] == [
            (
                date(2023, 12, 30),
                "assets.example_bank_checking=-400.0000 liabilities.example_card=400.0000",
            )
        ]
        # The card's register shows the payment in January; the ledger books
        # it in December. The report says so instead of calling it a mismatch.
        report = {r["file_account"]: r for r in stats["reconciliation"]}
        year_end = report[CARD]["balances"][0]
        assert (year_end["as_of"], year_end["kind"]) == ("2023-12-31", "year_end")
        assert Decimal(year_end["file_balance"]) == Decimal("0")
        assert Decimal(year_end["ledger_balance"]) == Decimal("400.00")
        assert Decimal(year_end["difference"]) == Decimal("400.00")
        assert Decimal(year_end["transfer_timing"]) == Decimal("400.00")
        assert Decimal(year_end["unexplained"]) == Decimal("0")
        assert report[CARD]["status"] == "explained"
        assert report[CHECKING]["status"] == "matches"
        # And the same file again still creates nothing.
        mapped = {
            "account_map": {
                CHECKING: "assets.example_bank_checking",
                CARD: "liabilities.example_card",
            }
        }
        assert nothing_created(ok(post(admin_client, tmp_path / "data", mapped)))

    def test_reminders_and_investment_rows_are_counted_not_imported(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        brokerage = store.add_account("Example Brokerage", "BROKERAGENORMAL")
        day = date(2024, 5, 1)
        store.row(checking, day, "-20.00", payee="Synthetic Grocer")
        store.reminder(checking, date(2030, 1, 1), "-80.00", payee="Synthetic Upcoming Bill")
        store.investment(brokerage, day, "-500.00")
        store.transfer(checking, brokerage, day, "300.00", payee="Synthetic Contribution")
        path = store.close()

        # The investment account is simply left out of the map.
        request = {"account_map": {CHECKING: {"create": {}}}}
        preview = ok(post(admin_client, path, request, preview=True))
        by_name = {a["name"]: a for a in preview["accounts"]}
        assert by_name[CHECKING]["counts"]["skipped_scheduled"] == 1
        assert by_name["Example Brokerage"]["counts"]["skipped_investment"] == 2
        assert by_name["Example Brokerage"]["investment"] is True
        assert preview["file"]["reminders"] == 1
        assert preview["file"]["investment_transactions"] == 2

        stats = ok(post(admin_client, path, request))
        assert (stats["skipped_scheduled"], stats["skipped_investment"]) == (1, 2)
        # The contribution leaves checking as a one-leg row.
        assert stats["one_leg_transfers"] == 1
        assert balances(admin_client) == {"assets.example_bank_checking": Decimal("-320.00")}
        # Investment accounts are not in the reconciliation report.
        assert [r["file_account"] for r in stats["reconciliation"]] == [CHECKING]
        left_out = stats["reconciliation"][0]["left_out"]
        assert left_out["reminders"] == {"rows": 1, "total": "-80.0000"}

    def test_a_transfer_that_links_nothing_stays_a_row_in_its_register(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        store.add_account(SAVINGS, "SAVINGS")
        _, (line,) = store.row(checking, date(2024, 5, 1), "-75.00", payee="Synthetic Move")
        store.sql(
            "UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZTRANSFER = ?, ZCATEGORYTAG = ?"
            " WHERE ZQUICKENID = ?",
            (SAVINGS, store.transfer_tag, line),
        )
        request = {"account_map": {CHECKING: {"create": {}}, SAVINGS: {"create": {}}}}
        preview = ok(post(admin_client, store.close(), request, preview=True))
        assert preview["file"]["unlinked_transfers"] == 1
        assert preview["file"]["linked_transfers"] == 0
        stats = ok(post(admin_client, tmp_path / "data", request))
        assert (stats["imported"], stats["transfers_created"]) == (1, 0)
        # Savings has no such row in the file, so it gets none.
        assert balances(admin_client) == {
            "assets.example_bank_checking": Decimal("-75.00"),
            "assets.example_bank_savings": Decimal("0"),
        }


# ---------------------------------------------------------------------------
# Preview: what the file knows
# ---------------------------------------------------------------------------


class TestPreview:
    def test_accounts_carry_type_closed_state_and_dates(
        self, admin_client: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        preview = ok(post(admin_client, data_file, preview=True))
        by_name = {a["name"]: a for a in preview["accounts"]}
        assert list(by_name) == list(dataset.ACCOUNTS)
        old = by_name[OLD_CARD]
        assert (old["quicken_type"], old["suggested_type"], old["type"]) == (
            "CREDITCARD",
            "credit_card",
            "credit_card",
        )
        assert (old["closed"], old["closed_on"]) == (True, "2023-09-30")
        assert (old["first_date"], old["last_date"]) == ("2023-01-01", "2023-04-01")
        assert old["suggested_path"] == "liabilities.example_old_card"
        assert (old["transactions"], old["mapped"], old["will_create"]) == (3, None, None)
        checking = by_name[CHECKING]
        assert (checking["closed"], checking["closed_on"]) == (False, None)
        assert (checking["first_date"], checking["last_date"]) == ("2023-01-01", "2024-01-04")
        assert checking["suggested_path"] == "assets.example_bank_checking"
        assert checking["transactions"] == 11
        assert by_name[SAVINGS]["suggested_type"] == "savings"
        assert preview["file"]["model_version"] == "ModelBundle 1"
        assert preview["file"]["transactions"] == 21
        assert preview["file"]["linked_transfers"] == 8
        assert preview["total_transactions"] == 21
        assert preview["date_range"] == {"start": "2023-01-01", "end": "2024-01-04"}
        # Read-only: nothing exists afterwards.
        assert transaction_count(migrated_engine) == 0
        assert admin_client.get("/accounts").json() == []

    def test_the_suggested_cutoff_comes_from_the_shared_preview(
        self, seeded: TestClient, data_file: Path
    ) -> None:
        preview = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}, preview=True))
        by_name = {a["name"]: a for a in preview["accounts"]}
        assert by_name[CHECKING]["mapped"]["path"] == "assets.example_bank_checking"
        # No feed has touched the account, so there is nothing to suggest.
        assert by_name[CHECKING]["default_cutoff"] is None

    def test_categories_say_where_they_resolve_and_what_would_be_created(
        self, seeded: TestClient, data_file: Path
    ) -> None:
        seeded.post(
            "/accounts",
            json={"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
        )
        request = {
            "account_map": ACCOUNT_MAP,
            "category_map": {"Food:Groceries": "expenses.groceries"},
        }
        preview = ok(post(seeded, data_file, request, preview=True))
        by_name = {c["name"]: c for c in preview["category_details"]}
        assert sorted(by_name) == sorted(dataset.CATEGORIES)
        groceries = by_name["Food:Groceries"]
        assert (groceries["entries"], groceries["total"], groceries["kind"]) == (
            3,
            "-195.4300",
            "expense",
        )
        assert groceries["mapped"] is True
        assert groceries["resolves_to"] == [
            {"path": "expenses.groceries", "entries": 3, "total": "-195.4300", "exists": True}
        ]
        rent = by_name["Housing:Rent"]
        assert rent["mapped"] is False
        assert rent["resolves_to"] == [
            {"path": "expenses.housing.rent", "entries": 1, "total": "-1200.0000", "exists": False}
        ]
        assert rent["suggested_path"] == "expenses.housing.rent"
        gross = by_name["Salary:Gross"]
        assert (gross["kind"], gross["suggested_path"]) == ("income", "income.salary.gross")
        assert gross["resolves_to"][0]["path"] == "income.salary.gross"
        # The commit then creates exactly the ones the preview called new.
        stats = ok(post(seeded, data_file, request))
        new = {
            target["path"]
            for c in preview["category_details"]
            for target in c["resolves_to"]
            if not target["exists"]
        }
        assert new <= set(stats["categories_created"])
        assert "expenses.groceries" not in stats["categories_created"]

    def test_a_category_used_both_ways_resolves_to_one_path(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """A purchase and its refund land in one category (#821): the one its
        Quicken kind gives."""
        store = QuickenStore(tmp_path / "data")
        card = store.add_account(CARD, "CREDITCARD")
        clothing = store.add_category("Clothing")
        store.row(card, date(2024, 5, 1), "-80.00", payee="Synthetic Outfitter", category=clothing)
        store.row(card, date(2024, 5, 9), "30.00", payee="Synthetic Outfitter", category=clothing)
        preview = ok(post(admin_client, store.close(), preview=True))
        (category,) = preview["category_details"]
        assert [(t["path"], t["entries"], t["total"]) for t in category["resolves_to"]] == [
            ("expenses.clothing", 2, "-50.0000"),
        ]
        assert category["suggested_path"] == "expenses.clothing"
        mapped = ok(
            post(
                admin_client,
                tmp_path / "data",
                {"category_map": {"Clothing": category["suggested_path"]}},
                preview=True,
            )
        )
        assert [t["path"] for t in mapped["category_details"][0]["resolves_to"]] == [
            "expenses.clothing"
        ]

    def test_the_quicken_kind_roots_a_category_and_the_total_roots_an_untyped_one(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """#821: an income category keeps its claw-back; a category with no
        Quicken type takes the sign of its total, once."""
        store = QuickenStore(tmp_path / "data")
        card = store.add_account(CARD, "CREDITCARD")
        rebates = store.add_category("Rebates", kind="income")
        misc = store.add_category("Misc", kind=None)
        store.row(card, date(2024, 5, 1), "-5.00", payee="Synthetic Store", category=rebates)
        store.row(card, date(2024, 5, 2), "40.00", payee="Synthetic Store", category=misc)
        store.row(card, date(2024, 5, 3), "-10.00", payee="Synthetic Store", category=misc)
        preview = ok(post(admin_client, store.close(), preview=True))
        paths = {
            c["name"]: [t["path"] for t in c["resolves_to"]] for c in preview["category_details"]
        }
        assert paths == {"Rebates": ["income.rebates"], "Misc": ["income.misc"]}

    def test_a_category_that_yields_no_path_is_named_before_the_commit_refuses_it(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        card = store.add_account(CARD, "CREDITCARD")
        odd = store.add_category("???")
        fine = store.add_category("Clothing")
        store.row(card, date(2024, 5, 1), "-8.00", payee="Synthetic Kiosk", category=odd)
        store.row(card, date(2024, 5, 2), "-9.00", payee="Synthetic Outfitter", category=fine)
        path = store.close()
        request: dict[str, Any] = {"account_map": {CARD: {"create": {}}}}
        preview = ok(post(admin_client, path, request, preview=True))
        details = {c["name"]: c for c in preview["category_details"]}
        assert "category_map" in details["???"]["error"]
        assert details["???"]["resolves_to"] == []
        assert details["Clothing"]["error"] is None
        refused = post(admin_client, path, request)
        assert refused.status_code == 422
        assert "'???'" in refused.json()["detail"]
        assert transaction_count(migrated_engine) == 0
        # Mapped, the preview is clean and the commit goes through.
        request["category_map"] = {"???": "expenses.misc"}
        mapped = ok(post(admin_client, path, request, preview=True))
        assert all(c["error"] is None for c in mapped["category_details"])
        assert ok(post(admin_client, path, request))["imported"] == 2


# ---------------------------------------------------------------------------
# Creating accounts in the request
# ---------------------------------------------------------------------------


class TestCreatingAccounts:
    def test_a_whole_file_imports_into_accounts_the_request_creates(
        self, admin_client: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        request = {
            "account_map": {
                CHECKING: {"create": {}},
                SAVINGS: {"create": {"name": "Rainy Day", "path": "assets.rainy_day"}},
                CARD: {"create": {"type": "credit_card"}},
                OLD_CARD: {"create": {}},
            }
        }
        preview = ok(post(admin_client, data_file, request, preview=True))
        by_name = {a["name"]: a for a in preview["accounts"]}
        assert by_name[SAVINGS]["will_create"] == {
            "name": "Rainy Day",
            "type": "savings",
            "path": "assets.rainy_day",
        }
        assert by_name[CHECKING]["will_create"]["path"] == "assets.example_bank_checking"
        assert admin_client.get("/accounts").json() == []  # the preview created none

        stats = ok(post(admin_client, data_file, request))
        assert sorted(stats["accounts_created"]) == [
            "assets.example_bank_checking",
            "assets.rainy_day",
            "liabilities.example_card",
            "liabilities.example_old_card",
        ]
        assert stats["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}
        created = {
            a["path"]: a
            for a in admin_client.get("/accounts", params={"include_closed": True}).json()
        }
        assert created["assets.rainy_day"]["name"] == "Rainy Day"
        assert created["liabilities.example_card"]["type"] == "credit_card"
        assert balances(admin_client)["assets.rainy_day"] == Decimal("1801.50")
        # Each creation is audited like any other.
        with migrated_engine.connect() as conn:
            audited = conn.execute(
                text("SELECT count(*) FROM audit_log WHERE action = 'account.create'")
            ).scalar_one()
        assert audited >= 4

        # The same request again (#859): each create entry finds the account
        # its first run created, and nothing new is imported. Mapping to them
        # imports nothing new either.
        rerun = ok(post(admin_client, data_file, request))
        assert nothing_created(rerun)
        assert rerun["accounts_created"] == []
        assert rerun["accounts_found"] == sorted(stats["accounts_created"])
        again = ok(
            post(
                admin_client,
                data_file,
                {
                    "account_map": {
                        CHECKING: "assets.example_bank_checking",
                        SAVINGS: "assets.rainy_day",
                        CARD: "liabilities.example_card",
                        OLD_CARD: "liabilities.example_old_card",
                    }
                },
            )
        )
        assert nothing_created(again)

    def test_every_account_must_be_mapped_created_or_left_out(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        resp = post(seeded, data_file, {"account_map": {CHECKING: ACCOUNT_MAP[CHECKING]}})
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        for name in (SAVINGS, CARD, OLD_CARD):
            assert repr(name) in detail
        assert transaction_count(migrated_engine) == 0

        # null leaves an account out; transfers into it become one-leg rows.
        request = {"account_map": {**ACCOUNT_MAP, OLD_CARD: None}}
        stats = ok(post(seeded, data_file, request))
        assert stats["per_account"][OLD_CARD]["skipped_unmapped"] == 3
        assert stats["per_account"][CHECKING]["one_leg_transfers"] == 1
        assert OLD_CARD not in {r["file_account"] for r in stats["reconciliation"]}

    def test_bad_requests_are_refused_before_anything_is_written(
        self, admin_client: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"account_map": {"No Such Account": {"create": {}}}}, "no account named"),
            ({"account_map": {CHECKING: {"create": {"type": "spaceship"}}}}, "choose one of"),
            (
                {
                    "account_map": {
                        CHECKING: {"create": {"path": "assets.same"}},
                        SAVINGS: {"create": {"path": "assets.same"}},
                    }
                },
                "would both be created",
            ),
            ({"account_map": {CHECKING: "assets.nowhere"}}, "assets.nowhere"),
        ]
        for request, message in cases:
            for preview in (True, False):
                resp = post(admin_client, data_file, request, preview=preview)
                assert resp.status_code in (404, 422), resp.text
                assert message in json.dumps(resp.json()), resp.text
        assert admin_client.get("/accounts").json() == []
        assert transaction_count(migrated_engine) == 0


# ---------------------------------------------------------------------------
# Reconciliation report
# ---------------------------------------------------------------------------


class TestReconciliation:
    def test_a_stray_year_cannot_stretch_the_report(
        self, seeded: TestClient, tmp_path: Path
    ) -> None:
        """Rows dated year 1 or 9999 are unreadable (#878), so the report
        has one point, not one per year end in between."""
        store = QuickenStore(tmp_path / "data")
        account = store.add_account(CHECKING)
        store.row(account, date(1, 1, 2), "-1.00", payee="Synthetic Too Early")
        store.row(account, date(2024, 3, 5), "-10.00", payee="Synthetic Kept")
        store.row(account, date(9999, 12, 30), "-1.00", payee="Synthetic Too Late")
        preview = ok(
            post(
                seeded,
                store.close(),
                {"account_map": {CHECKING: ACCOUNT_MAP[CHECKING]}},
                preview=True,
            )
        )
        (entry,) = preview["reconciliation"]
        assert [(b["as_of"], b["kind"]) for b in entry["balances"]] == [("2024-03-05", "last_row")]
        assert preview["file"]["unreadable_rows"] == 2
        assert "unreadable_rows" in {w["code"] for w in preview["warnings"]}

    def test_the_year_ends_are_bounded_before_they_are_built(self) -> None:
        """A cap keeps each account's latest year ends; the balances still
        count every earlier row."""
        from purser import quicken_import
        from purser.qif_import import QifAccountOptions

        rows = [
            core_qif.QifTransaction(
                date=date(year, 6, 1),
                amount=Decimal("1.00"),
                payee=None,
                memo=None,
                category=None,
                transfer_account=None,
                cleared=True,
            )
            for year in range(1950, 2025)
        ]
        full = quicken_import._file_points(rows, QifAccountOptions(), [])
        assert len(full) == 75  # 74 year ends and the last row
        capped = quicken_import._file_points(rows, QifAccountOptions(), [], max_year_ends=10)
        assert [p.as_of for p in capped] == [p.as_of for p in full[-11:]]
        assert [p.file_balance for p in capped] == [p.file_balance for p in full[-11:]]
        assert capped[-1].file_balance == Decimal("75.00")

    def test_file_balances_match_an_independent_running_balance_and_the_ledger(
        self, seeded: TestClient, data_file: Path
    ) -> None:
        request = {"account_map": ACCOUNT_MAP}
        preview = ok(post(seeded, data_file, request, preview=True))
        report = {r["file_account"]: r for r in preview["reconciliation"]}
        assert list(report) == list(dataset.ACCOUNTS)

        expected_dates = {
            CHECKING: [("2023-12-31", "year_end"), ("2024-01-04", "last_row")],
            SAVINGS: [("2023-12-31", "last_row")],
            CARD: [("2023-03-01", "last_row")],
            OLD_CARD: [("2023-04-01", "last_row")],
        }
        for name, entry in report.items():
            assert [(b["as_of"], b["kind"]) for b in entry["balances"]] == expected_dates[name]
            assert entry["status"] is None  # a preview has no ledger side yet
            for point in entry["balances"]:
                # The file's balance is the running balance of its rows.
                assert Decimal(point["file_balance"]) == dataset.balance(
                    name, date.fromisoformat(point["as_of"])
                )
                assert point["ledger_balance"] is None and point["difference"] is None
        assert Decimal(report[CHECKING]["balances"][0]["file_balance"]) == Decimal("3289.57")
        assert report[CHECKING]["left_out"]["zero_amount"] == {"rows": 1, "total": "0.0000"}

        stats = ok(post(seeded, data_file, request))
        after = {r["file_account"]: r for r in stats["reconciliation"]}
        for name, entry in after.items():
            before = report[name]
            assert [b["file_balance"] for b in entry["balances"]] == [
                b["file_balance"] for b in before["balances"]
            ]
            assert entry["account"]["path"] == ACCOUNT_MAP[name]
        for name in (SAVINGS, CARD, OLD_CARD):
            assert after[name]["status"] == "matches"
            for point in after[name]["balances"]:
                assert point["ledger_balance"] == point["file_balance"]
                assert Decimal(point["difference"]) == 0
        # Checking matches at the year end; at its last row the uncleared
        # check is expected, outside the balance, and reported as such.
        year_end, last = after[CHECKING]["balances"]
        assert Decimal(year_end["difference"]) == 0
        assert Decimal(last["file_balance"]) == Decimal("3249.57")
        assert Decimal(last["ledger_balance"]) == Decimal("3289.57")
        assert Decimal(last["difference"]) == Decimal("40.00")
        assert Decimal(last["uncleared"]) == Decimal("-40.00")
        assert Decimal(last["unexplained"]) == 0
        assert after[CHECKING]["status"] == "explained"

    def test_a_difference_is_reported_and_nothing_is_posted_to_hide_it(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        # The ledger already holds a row the file knows nothing about.
        seeded.post(
            "/accounts", json={"name": "Fees", "type": "category_expense", "path": "expenses.fees"}
        )
        resp = seeded.post(
            "/transactions",
            json={
                "account": ACCOUNT_MAP[SAVINGS],
                "category": "expenses.fees",
                "amount": "-7.00",
                "date": "2023-06-30",
                "description": "Synthetic fee",
                "status": "posted",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        stats = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        savings = next(r for r in stats["reconciliation"] if r["file_account"] == SAVINGS)
        (point,) = savings["balances"]
        assert Decimal(point["difference"]) == Decimal("-7.00")
        assert Decimal(point["unexplained"]) == Decimal("-7.00")
        assert savings["status"] == "differs"
        # No adjustment appeared: the balance is still off by the fee.
        assert balances(seeded)[ACCOUNT_MAP[SAVINGS]] == Decimal("1794.50")
        booked = " ".join(row[3] for row in ledger(migrated_engine))
        assert "adjust" not in booked

    def test_an_inverted_account_and_a_cutoff(self, seeded: TestClient, data_file: Path) -> None:
        request = {
            "account_map": ACCOUNT_MAP,
            "account_options": {
                CARD: {"invert": True},
                CHECKING: {"cutoff": "2023-06-01"},
            },
        }
        stats = ok(post(seeded, data_file, request))
        report = {r["file_account"]: r for r in stats["reconciliation"]}
        # The card's balance is reported as the import books it.
        (card_point,) = report[CARD]["balances"]
        assert Decimal(card_point["file_balance"]) == -dataset.balance(CARD, date(2023, 3, 1))
        # Checking stops at its last row before the cutoff, and is compared
        # once more on the day before it (#858); later rows are counted as
        # left out, with their money.
        last, eve = report[CHECKING]["balances"]
        assert (last["as_of"], last["kind"]) == ("2023-04-01", "last_row")
        assert Decimal(last["file_balance"]) == dataset.balance(CHECKING, date(2023, 4, 1))
        assert (eve["as_of"], eve["kind"]) == ("2023-05-31", "day_before_cutoff")
        assert Decimal(eve["file_balance"]) == dataset.balance(CHECKING, date(2023, 5, 31))
        assert report[CHECKING]["left_out"]["cutoff"] == {"rows": 3, "total": "-65.0000"}
        assert Decimal(last["unexplained"]) == Decimal(eve["unexplained"]) == 0


# ---------------------------------------------------------------------------
# close_closed
# ---------------------------------------------------------------------------


class TestCloseClosed:
    def test_a_settled_closed_account_closes_on_the_files_date(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        request = {"account_map": ACCOUNT_MAP, "close_closed": True}
        stats = ok(post(seeded, data_file, request))
        assert stats["closed"] == [
            {
                "file_account": OLD_CARD,
                "account": "liabilities.example_old_card",
                "closed_on": "2023-09-30",
                "file_closed_on": "2023-09-30",
            }
        ]
        assert stats["left_open"] == []
        accounts = {
            a["path"]: a for a in seeded.get("/accounts", params={"include_closed": True}).json()
        }
        assert accounts["liabilities.example_old_card"]["closed_at"].startswith("2023-09-30")
        assert accounts["assets.example_bank_checking"]["closed_at"] is None
        with migrated_engine.connect() as conn:
            audited = conn.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE action = 'account.close'"
                    " AND entity_id = CAST(:id AS uuid)"
                ),
                {"id": accounts["liabilities.example_old_card"]["id"]},
            ).scalar_one()
        assert audited == 1
        # A closed account takes no more rows, and the import still reruns.
        again = ok(post(seeded, data_file, request))
        assert nothing_created(again)
        assert (again["closed"], again["left_open"]) == ([], [])

    def test_without_the_flag_nothing_is_closed(self, seeded: TestClient, data_file: Path) -> None:
        stats = ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        assert (stats["closed"], stats["left_open"]) == ([], [])
        accounts = seeded.get("/accounts", params={"include_closed": True}).json()
        assert all(a["closed_at"] is None for a in accounts)

    def test_a_closed_account_with_money_or_open_rows_is_left_open_and_reported(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        closed_on = date(2022, 6, 30)
        owing = store.add_account("Example Owing Card", "CREDITCARD", closed_on=closed_on)
        waiting = store.add_account("Example Waiting Card", "CREDITCARD", closed_on=closed_on)
        late = store.add_account("Example Late Card", "CREDITCARD", closed_on=closed_on)
        empty = store.add_account("Example Empty Card", "CREDITCARD", closed_on=None)
        store.row(owing, date(2022, 5, 1), "-30.00", payee="Synthetic Grocer")
        # Nets to zero in Quicken, but one row never cleared.
        store.row(waiting, date(2022, 5, 1), "-20.00", payee="Synthetic Grocer")
        store.row(waiting, date(2022, 5, 9), "20.00", payee="Synthetic Refund", status=UNCLEARED)
        # Quicken let the last row be dated after the closing date.
        store.row(late, date(2022, 5, 1), "-10.00", payee="Synthetic Grocer")
        store.row(late, date(2022, 7, 15), "10.00", payee="Synthetic Refund")
        store.row(empty, date(2022, 5, 1), "-1.00", payee="Synthetic Grocer")
        names = ["Example Owing Card", "Example Waiting Card", "Example Late Card"]
        request = {
            "account_map": {name: {"create": {}} for name in [*names, "Example Empty Card"]},
            "close_closed": True,
        }
        stats = ok(post(admin_client, store.close(), request))
        assert stats["closed"] == [
            {
                "file_account": "Example Late Card",
                "account": "liabilities.example_late_card",
                "closed_on": "2022-07-15",  # never before its last transaction
                "file_closed_on": "2022-06-30",
            }
        ]
        left = {entry["file_account"]: entry for entry in stats["left_open"]}
        assert sorted(left) == ["Example Owing Card", "Example Waiting Card"]
        assert (left["Example Owing Card"]["reason"], left["Example Owing Card"]["balance"]) == (
            "balance",
            "-30.0000",
        )
        assert left["Example Waiting Card"]["reason"] == "balance"
        accounts = {
            a["name"]: a
            for a in admin_client.get("/accounts", params={"include_closed": True}).json()
        }
        assert accounts["Example Owing Card"]["closed_at"] is None
        assert accounts["Example Waiting Card"]["closed_at"] is None
        assert accounts["Example Empty Card"]["closed_at"] is None  # open in the file
        assert accounts["Example Late Card"]["closed_at"].startswith("2022-07-15")
        # Nothing was posted to force a close.
        assert balances(admin_client)["liabilities.example_owing_card"] == Decimal("-30.00")

    def test_an_account_two_file_accounts_share_is_not_closed_for_one_of_them(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        old = store.add_account("Example Old Wallet", "CASH", closed_on=date(2022, 6, 30))
        new = store.add_account("Example Wallet", "CASH")
        store.row(old, date(2022, 5, 1), "5.00", payee="Synthetic Found")
        store.row(old, date(2022, 5, 2), "-5.00", payee="Synthetic Kiosk")
        store.row(new, date(2023, 5, 1), "5.00", payee="Synthetic Found")
        store.row(new, date(2023, 5, 2), "-5.00", payee="Synthetic Kiosk")
        admin_client.post(
            "/accounts", json={"name": "Wallet", "type": "cash", "path": "assets.wallet"}
        )
        request = {
            "account_map": {
                "Example Old Wallet": "assets.wallet",
                "Example Wallet": "assets.wallet",
            },
            "close_closed": True,
        }
        stats = ok(post(admin_client, store.close(), request))
        assert stats["closed"] == []
        (left,) = stats["left_open"]
        assert (left["file_account"], left["reason"]) == ("Example Old Wallet", "shared_account")
        assert "'Example Wallet'" in left["detail"]
        (wallet,) = admin_client.get("/accounts").json()
        assert wallet["closed_at"] is None


# ---------------------------------------------------------------------------
# The REST surface
# ---------------------------------------------------------------------------


class TestRest:
    def test_both_routes_need_write_scope_because_they_take_an_upload(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        """The preview writes nothing to the ledger, but an upload spends the
        server's disk: a read-only token may not send one."""
        raw = seeded.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
        reader = {"Authorization": f"Bearer {raw}"}
        request = {"account_map": ACCOUNT_MAP}
        for preview in (True, False):
            denied = post(seeded, data_file, request, preview=preview, headers=reader)
            assert denied.status_code == 403
            assert denied.json()["detail"] == "requires scope: write"
        raw = seeded.post("/tokens", json={"name": "writer"}).json()["token"]
        writer = {"Authorization": f"Bearer {raw}"}
        assert post(seeded, data_file, request, preview=True, headers=writer).status_code == 200
        assert transaction_count(migrated_engine) == 0

    def test_both_routes_need_read_scope_because_they_answer_with_the_ledger(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        """Mapped accounts, existing categories, rows already imported and
        the ledger's balances are reads (#878): write alone, as for the QIF
        and CSV previews, may not see them."""
        raw = seeded.post("/tokens", json={"name": "drop-box", "scopes": ["write"]}).json()
        write_only = {"Authorization": f"Bearer {raw['token']}"}
        request = {"account_map": ACCOUNT_MAP}
        for preview in (True, False):
            denied = post(seeded, data_file, request, preview=preview, headers=write_only)
            assert denied.status_code == 403
            assert denied.json()["detail"] == "requires scope: read"
        assert transaction_count(migrated_engine) == 0

    def test_a_file_the_reader_will_not_run_is_a_422_in_words(
        self, seeded: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Not a 500 and not a stack trace (#878): the code, the reader's
        sentence, and no server path."""
        for preview in (True, False):
            disguised = _disguised(tmp_path / str(preview))
            resp = post(seeded, disguised, {"account_map": {}}, preview=preview)
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert detail["code"] == "not_quicken"
            assert detail["message"].startswith(
                "the uploaded file is not a Quicken for Mac data file Purser can read: "
                "it defines views (Z_METADATA)"
            )
            assert str(tmp_path) not in resp.text
        assert transaction_count(migrated_engine) == 0

    def test_numbers_the_ledger_cannot_hold_are_unreadable_rows_or_a_422_in_words(
        self,
        seeded: TestClient,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """An amount past what the ledger's columns hold reads as no number
        (an unreadable row); and should a product or sum still overflow, the
        answer is a 422 in words, never a 500 (#878)."""
        store = QuickenStore(tmp_path / "data")
        account = store.add_account(CHECKING)
        store.row(account, date(2024, 3, 5), "-10.00", payee="Synthetic Kept")
        for n, amount in enumerate(("1E+20", "9" * 20, str(2**63 - 1))):
            pk, _ = store.row(account, date(2024, 3, 6 + n), "1.00", payee="Synthetic Huge")
            store.sql("UPDATE ZTRANSACTION SET ZAMOUNT = ? WHERE Z_PK = ?", (amount, pk))
        path = store.close()
        request = {"account_map": {CHECKING: ACCOUNT_MAP[CHECKING]}}
        preview = ok(post(seeded, path, request, preview=True))
        assert preview["file"]["unreadable_rows"] == 3
        assert ok(post(seeded, path, request))["imported"] == 1

        from sqlalchemy.exc import DataError

        from purser import quicken_import

        def preview_overflows(*args: Any, **kwargs: Any) -> Any:
            Decimal("1E+30").quantize(Decimal("0.01"))  # more digits than the context holds
            raise AssertionError("unreachable")

        def commit_overflows(*args: Any, **kwargs: Any) -> Any:
            from psycopg import errors as pg_errors

            raise DataError(
                "INSERT", {}, pg_errors.NumericValueOutOfRange("numeric field overflow")
            )

        monkeypatch.setattr(quicken_import, "preview", preview_overflows)
        monkeypatch.setattr(quicken_import, "commit", commit_overflows)
        before = transaction_count(migrated_engine)
        for as_preview in (True, False):
            resp = post(seeded, path, request, preview=as_preview)
            assert resp.status_code == 422, resp.text
            assert "larger than Purser's ledger can hold" in resp.json()["detail"]
        assert transaction_count(migrated_engine) == before

    def test_no_credentials_no_upload(
        self, clean_db: None, client: TestClient, data_file: Path
    ) -> None:
        for preview in (True, False):
            assert post(client, data_file, preview=preview).status_code == 401

    def test_the_commit_is_archived_first_and_audited(
        self, seeded: TestClient, data_file: Path, migrated_engine: Engine
    ) -> None:
        import hashlib

        from purser import crypto

        archived = quicken_mac.dump(quicken_mac.read(data_file))
        digest = hashlib.sha256(archived.encode()).hexdigest()
        ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        ok(post(seeded, data_file, {"account_map": ACCOUNT_MAP}))
        with migrated_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, connection_id, payload_enc FROM raw_fetches"
                    " WHERE source = 'quicken' AND content_hash = :h"
                ),
                {"h": digest},
            ).all()
            feed_linked = conn.execute(
                text("SELECT count(*) FROM transactions WHERE source_fetch_id IS NOT NULL")
            ).scalar_one()
        # raw_fetches is never truncated between tests: one row for this text
        # however often the suite ran, and its content is what the reader
        # took from the file, not the file.
        assert len(rows) == 1
        raw_id, connection_id, payload = rows[0]
        assert connection_id is None
        assert crypto.decrypt(bytes(payload)) == archived
        assert feed_linked == 0
        from sqlalchemy import select

        import purser.db
        from purser.models import AuditLog

        with purser.db.get_sessionmaker()() as session:
            audits = [
                row.before_after["after"]
                for row in session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == "quicken.import")
                    .order_by(AuditLog.at)
                ).scalars()
                if row.before_after
            ]
        first, rerun = audits[-2], audits[-1]
        assert first["imported"] == 10
        # The first run of this text in the database archived it; any later
        # run (this suite never truncates the archive) finds it there.
        assert first["raw_fetch_id"] in (str(raw_id), None)
        assert (rerun["imported"], rerun["raw_fetch_id"]) == (0, None)

    @pytest.mark.parametrize(
        ("content", "code", "says"),
        [
            (b"Date,Payee,Amount\n2024-03-05,Synthetic,-1.00\n", "not_a_database", "password"),
            (bytes((i * 37 + 11) % 256 for i in range(4096)), "not_a_database", "remove it"),
            (b"", "not_quicken", "is empty"),
        ],
    )
    def test_an_unusable_file_is_a_422_with_a_message_to_act_on(
        self, admin_client: TestClient, tmp_path: Path, content: bytes, code: str, says: str
    ) -> None:
        path = tmp_path / "upload"
        path.write_bytes(content)
        for preview in (True, False):
            resp = post(admin_client, path, preview=preview)
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert detail["code"] == code
            assert says in detail["message"]
            # The server's temporary path stays out of the answer.
            assert "the uploaded file" in detail["message"]
            assert "purser-quicken-" not in resp.text and "Traceback" not in resp.text

    def test_a_newer_schema_and_a_foreign_database_over_rest(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "newer", model_version="ModelBundle 999")
        store.sql("ALTER TABLE ZTRANSACTION RENAME COLUMN ZAMOUNT TO ZVALUE")
        resp = post(admin_client, store.close(), preview=True)
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["code"] == "unsupported_schema"
        assert "ZTRANSACTION.ZAMOUNT" in detail["message"]

        import sqlite3

        other = tmp_path / "other"
        with sqlite3.connect(other) as db:
            db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        resp = post(admin_client, other)
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "not_quicken"

    def test_a_small_file_with_a_deep_category_chain_is_a_422_in_words(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """A few hundred KiB of nested categories cannot make the server build
        a long path for every line (#1081 review): refused as data, at once."""
        from tests.test_quicken_mac import category_chain

        path = category_chain(tmp_path / "data", 1000, "Level", lines=2000)
        assert path.stat().st_size < 1024 * 1024
        for preview in (True, False):
            resp = post(admin_client, path, {"account_map": {}}, preview=preview)
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert detail["code"] == "not_quicken"
            assert "a category nests more than 32 levels deep" in detail["message"]

    def test_a_small_file_with_a_long_shared_payee_is_a_422_in_words(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """One 256 KiB payee on 2,000 rows (#1081 review): the commit would
        copy it once per row; refused as data at the read, on both routes."""
        store = QuickenStore(tmp_path / "data")
        account = store.add_account("Example Checking")
        for _ in range(2000):
            store.row(account, date(2024, 3, 5), "-1.00", payee="p" * 256 * 1024)
        path = store.close()
        assert path.stat().st_size < 1024 * 1024
        for preview in (True, False):
            resp = post(admin_client, path, {"account_map": {}}, preview=preview)
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert detail["code"] == "not_quicken"
            assert "a name is longer than 1,024 characters" in detail["message"]

    def test_the_request_must_be_multipart_with_a_file_and_valid_options(
        self, admin_client: TestClient, data_file: Path
    ) -> None:
        as_json = admin_client.post("/import/quicken/preview", json={"account_map": {}})
        assert as_json.status_code == 415
        assert "multipart/form-data" in as_json.json()["detail"]

        no_file = admin_client.post("/import/quicken/preview", files={"request": (None, "{}")})
        assert no_file.status_code == 422
        assert "'file' part is missing" in no_file.json()["detail"]

        with data_file.open("rb") as handle:
            bad = admin_client.post(
                "/import/quicken",
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": json.dumps({"account_options": {CHECKING: {"cutoff": "soon"}}})},
            )
        assert bad.status_code == 422
        assert bad.json()["detail"][0]["loc"][:2] == ["request", "account_options"]

        with data_file.open("rb") as handle:
            not_json = admin_client.post(
                "/import/quicken",
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": "account_map=everything"},
            )
        assert not_json.status_code == 422

    def test_the_upload_has_its_own_size_limit(
        self,
        clean_db: None,
        migrated_engine: Engine,
        data_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The data file is far larger than a JSON request may be: the two
        upload routes take it up to PURSER_QUICKEN_MAX_FILE_BYTES, as
        multipart only, and every other request keeps the general limit."""
        from purser.api.app import create_app
        from purser.config import get_settings

        size = data_file.stat().st_size
        monkeypatch.setenv("PURSER_MAX_REQUEST_BYTES", "2048")
        monkeypatch.setenv("PURSER_QUICKEN_MAX_FILE_BYTES", str(size + 4096))
        get_settings.cache_clear()
        try:
            with TestClient(create_app()) as client:
                assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
                assert size > 2048
                assert post(client, data_file, preview=True).status_code == 200
                # JSON on the upload path is buffered before routing: general limit.
                big_json = client.post(
                    "/import/quicken/preview",
                    content=b'{"x": "' + b"A" * 4096 + b'"}',
                    headers={"Content-Type": "application/json"},
                )
                assert big_json.status_code == 413
                assert "2048 bytes" in big_json.json()["detail"]
                # Multipart anywhere else keeps the general limit too.
                with data_file.open("rb") as handle:
                    elsewhere = client.post("/accounts", files={"file": ("data", handle)})
                assert elsewhere.status_code == 413

            monkeypatch.setenv("PURSER_QUICKEN_MAX_FILE_BYTES", str(size // 2))
            get_settings.cache_clear()
            with TestClient(create_app()) as client:
                refused = post(client, data_file, preview=True)
                assert refused.status_code == 413
                assert f"{size // 2} bytes" in refused.json()["detail"]
        finally:
            monkeypatch.delenv("PURSER_MAX_REQUEST_BYTES")
            monkeypatch.delenv("PURSER_QUICKEN_MAX_FILE_BYTES")
            get_settings.cache_clear()


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_dry_run_then_apply_from_a_request_file(
        self, admin_client: TestClient, data_file: Path, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        from purser.cli import app

        runner = CliRunner()
        request_file = tmp_path / "request.json"
        # 1. Explore the file and write a starting request.
        result = runner.invoke(
            app, ["import-quicken", str(data_file), "--write-request", str(request_file)]
        )
        assert result.exit_code == 0, result.output
        assert "Dry run" in result.output
        assert OLD_CARD in result.output and "closed 2023-09-30" in result.output
        request = json.loads(request_file.read_text())
        assert request["account_map"][CHECKING] == {
            "create": {
                "name": CHECKING,
                "type": "checking",
                "path": "assets.example_bank_checking",
            }
        }
        # Decision 204: accounts Quicken closed are closed once they hold nothing.
        assert request["close_closed"] is True
        assert transaction_count(migrated_engine) == 0

        # 2. Dry run with the request: still nothing written.
        request_file.write_text(json.dumps(request))
        result = runner.invoke(
            app, ["import-quicken", str(data_file), "--request", str(request_file)]
        )
        assert result.exit_code == 0, result.output
        assert "would import" in result.output
        assert transaction_count(migrated_engine) == 0

        # 3. Apply.
        result = runner.invoke(
            app, ["import-quicken", str(data_file), "--request", str(request_file), "--apply"]
        )
        assert result.exit_code == 0, result.output
        assert "Imported" in result.output
        assert f"closed {OLD_CARD}" in result.output
        assert balances(admin_client)["assets.example_bank_savings"] == Decimal("1801.50")
        with migrated_engine.connect() as conn:
            actor = conn.execute(
                text(
                    "SELECT actor_token_id FROM audit_log WHERE action = 'quicken.import'"
                    " ORDER BY at DESC LIMIT 1"
                )
            ).scalar_one()
        assert actor is None  # an operator command: no token acted

        # 4. JSON output for a program, and the rerun creates nothing.
        result = runner.invoke(
            app,
            ["import-quicken", str(data_file), "--request", str(request_file), "--apply", "--json"],
        )
        # The same request runs again (#859): the accounts it created are found.
        assert result.exit_code == 0, result.output
        rerun = json.loads(result.output)
        assert nothing_created(rerun)
        assert rerun["accounts_created"] == [] and len(rerun["accounts_found"]) == 4

    def test_errors_are_one_line_without_a_traceback(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        from purser.cli import app

        runner = CliRunner()
        missing = runner.invoke(app, ["import-quicken", str(tmp_path / "nowhere")])
        assert missing.exit_code == 1
        assert missing.output.startswith("error: ")
        assert "does not exist" in missing.output and "Traceback" not in missing.output

        not_quicken = tmp_path / "notes.txt"
        not_quicken.write_text("not a database\n")
        refused = runner.invoke(app, ["import-quicken", str(not_quicken)])
        assert refused.exit_code == 1
        assert "Show Package Contents" in refused.output and "Traceback" not in refused.output

        path = dataset.build_store(tmp_path / "data")
        no_request = runner.invoke(app, ["import-quicken", str(path), "--apply"])
        assert no_request.exit_code == 2
        assert "--request" in no_request.output

        # A number the ledger cannot hold is one line too, not a traceback (#878).
        from purser import quicken_import

        def overflows(*args: Any, **kwargs: Any) -> Any:
            Decimal("1E+30").quantize(Decimal("0.01"))  # more digits than the context holds
            raise AssertionError("unreachable")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(quicken_import, "preview", overflows)
            too_large = runner.invoke(app, ["import-quicken", str(path)])
        assert too_large.exit_code == 1
        assert too_large.output.startswith("error: the file holds an amount")
        assert "Traceback" not in too_large.output

        # A file whose tables are something else is refused in words (#878).
        disguised = runner.invoke(app, ["import-quicken", str(_disguised(tmp_path / "crafted"))])
        assert disguised.exit_code == 1
        assert disguised.output.startswith("error: ")
        assert "is not a Quicken for Mac data file Purser can read" in disguised.output
        assert "Traceback" not in disguised.output


# ---------------------------------------------------------------------------
# Planner: the pieces the data file added
# ---------------------------------------------------------------------------


class TestPlanner:
    def test_peer_dates_join_two_sides_into_one_group(self) -> None:
        from purser import qif_import

        early, late = date(2024, 1, 30), date(2024, 2, 2)
        parsed = core_qif.QifFile(
            accounts=[("A", "checking"), ("B", "checking")],
            transactions={
                "A": [
                    core_qif.QifTransaction(
                        date=early,
                        amount=Decimal("-50.00"),
                        payee="Synthetic Move",
                        memo=None,
                        category=None,
                        transfer_account="B",
                        cleared=True,
                        peer_date=late,
                    )
                ],
                "B": [
                    core_qif.QifTransaction(
                        date=late,
                        amount=Decimal("50.00"),
                        payee="Synthetic Move",
                        memo=None,
                        category=None,
                        transfer_account="A",
                        cleared=True,
                        peer_date=early,
                    )
                ],
            },
        )
        collected = qif_import._collect(parsed, {})
        (group,) = collected.groups
        assert [leg.booked for leg in group.legs] == [early, early]
        assert [leg.date for leg in group.legs] == [early, late]
        # The timing is known once the classification has booked the transfer.
        assert collected.booked_early == {}
        _, actions = qif_import._classify(collected, set(), set())
        (transfer,) = actions
        assert isinstance(transfer, qif_import._TransferCreate) and transfer.date == early
        assert collected.booked_early == {"B": [(early, late, Decimal("50.00"))]}
        # Each side answers to its own cutoff with its own date.
        cut = {"B": qif_import.QifAccountOptions(cutoff=date(2024, 2, 1))}
        (group,) = qif_import._collect(parsed, cut).groups
        a_leg, b_leg = group.legs
        assert (a_leg.self_older, a_leg.other_older) == (True, False)
        assert (b_leg.self_older, b_leg.other_older) == (False, True)

    @staticmethod
    def _leg(day: date, amount: str, other: str, peer: date) -> core_qif.QifTransaction:
        return core_qif.QifTransaction(
            date=day,
            amount=Decimal(amount),
            payee="Synthetic Payment",
            memo=None,
            category=None,
            transfer_account=other,
            cleared=True,
            peer_date=peer,
        )

    @staticmethod
    def _money_on(actions: list[Any], account: str) -> Decimal:
        from purser import qif_import

        total = Decimal(0)
        for action in actions:
            if isinstance(action, qif_import._FlatCreate) and action.qif_name == account:
                total += action.amount
            if isinstance(action, qif_import._TransferCreate):
                if action.to_name == account:
                    total += action.amount
                if action.from_name == account:
                    total -= action.amount
        return total

    def test_a_dated_apart_transfer_straddling_a_cutoff_is_classified_per_side(self) -> None:
        """One transfer: it left A on the 5th and reached B on the 7th. With a
        cutoff on B on the 6th the feed owns B's side, so A gets a one-leg
        row and B nothing; with the cutoff on A instead, B gets the one-leg
        row; with neither, one transfer on the 5th."""
        from purser import qif_import

        jan5, jan7, cut = date(2024, 1, 5), date(2024, 1, 7), date(2024, 1, 6)
        parsed = core_qif.QifFile(
            accounts=[("A", "checking"), ("B", "credit_card")],
            transactions={
                "A": [self._leg(jan5, "-100.00", "B", jan7)],
                "B": [self._leg(jan7, "100.00", "A", jan5)],
            },
        )

        def run(options: dict[str, Any]) -> tuple[dict[str, Any], list[Any], Any]:
            collected = qif_import._collect(parsed, options)
            counts, actions = qif_import._classify(collected, set(), set())
            return counts, actions, collected

        counts, actions, collected = run({"B": qif_import.QifAccountOptions(cutoff=cut)})
        assert (counts["A"].one_leg_transfers, counts["B"].skipped_cutoff) == (1, 1)
        assert self._money_on(actions, "A") == Decimal("-100.00")
        assert self._money_on(actions, "B") == Decimal("0")
        (flat,) = actions
        assert flat.date == jan5
        assert collected.booked_early == {}  # nothing is booked ahead of its own date

        counts, actions, _ = run({"A": qif_import.QifAccountOptions(cutoff=cut)})
        # A's row (the 5th) is older than A's cutoff; B's (the 7th) has none.
        assert (counts["A"].transfers, counts["B"].transfers) == (1, 1)
        counts, actions, _ = run({"A": qif_import.QifAccountOptions(cutoff=jan5)})
        assert (counts["A"].skipped_cutoff, counts["B"].one_leg_transfers) == (1, 1)
        (flat,) = actions
        assert (flat.qif_name, flat.date, flat.amount) == ("B", jan7, Decimal("100.00"))

        counts, actions, collected = run({})
        (transfer,) = actions
        assert transfer.date == jan5
        assert collected.booked_early == {"B": [(jan5, jan7, Decimal("100.00"))]}

    def test_equal_transfers_whose_other_sides_are_dated_apart_keep_their_own_twin(self) -> None:
        """Two equal A->B transfers on one day in A. X reaches B after B's
        cutoff (the feed owns that row), Y before it. Legs used to be numbered
        in each register's own date order, so X's A leg joined Y's B leg: B
        got a transfer and a one-leg row, 200 before the cutoff instead of
        100. Each leg now joins its own other side."""
        from purser import qif_import

        jan5, jan7 = date(2024, 1, 5), date(2024, 1, 7)
        parsed = core_qif.QifFile(
            accounts=[("A", "checking"), ("B", "credit_card")],
            transactions={
                "A": [self._leg(jan5, "-100.00", "B", jan7), self._leg(jan5, "-100.00", "B", jan5)],
                "B": [self._leg(jan5, "100.00", "A", jan5), self._leg(jan7, "100.00", "A", jan5)],
            },
        )
        options = {"B": qif_import.QifAccountOptions(cutoff=date(2024, 1, 6))}
        collected = qif_import._collect(parsed, options)
        for group in collected.groups:
            # Both legs of a group carry the same pair of dates: one transfer.
            assert len({(leg.date, leg.booked) for leg in group.legs}) <= 2
            assert len({frozenset((leg.self_older, leg.other_older)) for leg in group.legs}) == 1
        counts, actions = qif_import._classify(collected, set(), set())
        assert counts["B"].skipped_cutoff == 1, counts["B"]
        assert counts["B"].transfers == 1 and counts["B"].one_leg_transfers == 0
        assert self._money_on(actions, "B") == Decimal("100.00")
        assert (counts["A"].transfers, counts["A"].one_leg_transfers) == (1, 1)
        assert self._money_on(actions, "A") == Decimal("-200.00")
        # Whichever register lists its rows first, the pairing is the same.
        swapped = core_qif.QifFile(
            accounts=parsed.accounts,
            transactions={
                "B": list(reversed(parsed.transactions["B"])),
                "A": list(reversed(parsed.transactions["A"])),
            },
        )
        counts, actions = qif_import._classify(qif_import._collect(swapped, options), set(), set())
        assert self._money_on(actions, "B") == Decimal("100.00")
        assert counts["B"].skipped_cutoff == 1

    def test_without_a_peer_date_nothing_changes(self) -> None:
        from purser import qif_import

        parsed = core_qif.parse(dataset.as_qif())
        collected = qif_import._collect(parsed, {})
        qif_import._classify(collected, set(), set())
        assert collected.booked_early == {}
        for group in collected.groups:
            assert all(leg.booked == leg.date for leg in group.legs)


class TestPlannerFixesTheDataFileNeeded:
    """Two planner cases a whole Quicken file brings out. Both are the shared
    planner's, so the QIF form is checked beside the data file."""

    def test_two_equal_moves_to_two_accounts_left_out_are_two_rows(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Two contributions of one amount, on one day, with one payee, to two
        investment accounts the import leaves out: two one-leg rows. The
        second used to be taken for a duplicate of the first and dropped."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        plan_a = store.add_account("Example Plan A", "DEFERREDCOMPRETIREMENT401K")
        plan_b = store.add_account("Example Plan B", "DEFERREDCOMPRETIREMENT401K")
        day = date(2024, 3, 1)
        for plan in (plan_a, plan_b):
            store.transfer(checking, plan, day, "250.00", payee="Synthetic Contribution")
        path = store.close()
        request = {"account_map": {CHECKING: {"create": {}}}}
        preview = ok(post(admin_client, path, request, preview=True))
        stats = ok(post(admin_client, path, request))
        assert stats["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}
        assert (stats["one_leg_transfers"], stats["skipped"]) == (2, 0)
        assert balances(admin_client) == {"assets.example_bank_checking": Decimal("-500.00")}
        assert stats["reconciliation"][0]["status"] == "matches"
        before = ledger(migrated_engine)
        assert len({row[0] for row in before}) == 2  # two identities
        again = ok(post(admin_client, path, {"account_map": {CHECKING: ACCOUNT_MAP[CHECKING]}}))
        assert nothing_created(again) and again["skipped"] == 2
        assert ledger(migrated_engine) == before

        # The same two rows as QIF text.
        fresh_qif = (
            f"!Account\nN{CHECKING}\nTBank\n^\n!Type:Bank\n"
            "D3/1/2024\nT-250.00\nPSynthetic Contribution\nL[Example Plan A]\n^\n"
            "D3/1/2024\nT-250.00\nPSynthetic Contribution\nL[Example Plan B]\n^\n"
            "!Account\nNExample Plan A\nTInvst\n^\n!Account\nNExample Plan B\nTInvst\n^\n"
        )
        qif = ok(
            admin_client.post(
                "/import/qif",
                json={"content": fresh_qif, "account_map": {CHECKING: ACCOUNT_MAP[CHECKING]}},
            )
        )
        assert nothing_created(qif) and qif["skipped"] == 2  # the same two identities

    def test_a_transfer_beside_an_identical_ordinary_row_is_still_a_transfer(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """One day, one amount, one payee, twice in checking: once as an
        ordinary row and once as a transfer to savings. The ordinary row,
        planned first, used to be taken for the transfer's one-leg form, and
        the transfer was dropped from both accounts."""
        for name, kind, path in [
            ("Checking", "checking", "assets.checking"),
            ("Savings", "savings", "assets.savings"),
        ]:
            admin_client.post("/accounts", json={"name": name, "type": kind, "path": path})
        content = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            "D3/1/2024\nT-75.00\nPSynthetic Move\nLHousehold\n^\n"
            "D3/1/2024\nT-75.00\nPSynthetic Move\nL[Savings]\n^\n"
            "!Account\nNSavings\nTBank\n^\n!Type:Bank\n"
            "D3/1/2024\nT75.00\nPSynthetic Move\nL[Checking]\n^\n"
        )
        body = {
            "content": content,
            "account_map": {"Checking": "assets.checking", "Savings": "assets.savings"},
        }
        preview = ok(admin_client.post("/import/qif/preview", json=body))
        stats = ok(admin_client.post("/import/qif", json=body))
        assert stats["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}
        assert (stats["imported"], stats["transfers_created"], stats["skipped"]) == (1, 1, 0)
        assert balances(admin_client) == {
            "assets.checking": Decimal("-150.00"),
            "assets.savings": Decimal("75.00"),
        }
        again = ok(admin_client.post("/import/qif", json=body))
        assert nothing_created(again) and again["skipped"] == 3

    def test_a_split_that_nets_to_zero_around_transfer_lines_is_booked(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """A deposit passed straight on: 1,000 of salary in, 600 to savings
        and 400 to the card, total 0.00. It is not a zero-amount marker row:
        its lines move money, and the other accounts' rows pair with them."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        card = store.add_account(CARD, "CREDITCARD")
        salary = store.add_category("Salary", kind="income")
        day = date(2024, 3, 1)
        _, (_, to_savings, to_card) = store.row(
            checking,
            day,
            "0.00",
            payee="Synthetic Employer",
            lines=[Line("1000.00", salary), Line("-600.00"), Line("-400.00")],
        )
        _, (in_savings,) = store.row(savings, day, "600.00", payee="Synthetic Employer")
        _, (in_card,) = store.row(card, day, "400.00", payee="Synthetic Employer")
        store.link(to_savings, in_savings)
        store.link(to_card, in_card)
        # A true zero-amount marker row stays out.
        store.row(checking, day, "0.00", payee="Synthetic Statement Note")
        path = store.close()
        request = {
            "account_map": {CHECKING: {"create": {}}, SAVINGS: {"create": {}}, CARD: {"create": {}}}
        }
        preview = ok(post(admin_client, path, request, preview=True))
        stats = ok(post(admin_client, path, request))
        assert stats["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}
        assert (stats["imported"], stats["transfers_created"]) == (1, 2)
        assert (stats["split_transfers"], stats["skipped_zero_amount"]) == (2, 1)
        assert balances(admin_client) == {
            "assets.example_bank_checking": Decimal("0"),
            "assets.example_bank_savings": Decimal("600.00"),
            "liabilities.example_card": Decimal("400.00"),
        }
        booked = sorted(row[3] for row in ledger(migrated_engine))
        assert booked == [
            "assets.example_bank_checking=-400.0000 liabilities.example_card=400.0000",
            "assets.example_bank_checking=-600.0000 assets.example_bank_savings=600.0000",
            "assets.example_bank_checking=1000.0000 income.salary=-1000.0000",
        ]
        assert {r["status"] for r in stats["reconciliation"]} == {"matches"}
        left_out = {r["file_account"]: r["left_out"] for r in stats["reconciliation"]}
        assert left_out[CHECKING]["zero_amount"]["rows"] == 1  # the marker row alone

    def test_a_zero_total_split_of_transfer_lines_alone(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """The QIF form of a pure pass-through: 500 in from savings and out
        to the card in one row of 0.00. One transfer each way, nothing else."""
        for name, kind, path in [
            ("Checking", "checking", "assets.checking"),
            ("Savings", "savings", "assets.savings"),
            ("Card", "credit_card", "liabilities.card"),
        ]:
            admin_client.post("/accounts", json={"name": name, "type": kind, "path": path})
        content = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            "D3/1/2024\nT0.00\nPSynthetic Sweep\nL--Split--\n"
            "S[Savings]\n$500.00\nS[Card]\n$-500.00\n^\n"
            "!Account\nNSavings\nTBank\n^\n!Type:Bank\n"
            "D3/1/2024\nT-500.00\nPSynthetic Sweep\nL[Checking]\n^\n"
            "!Account\nNCard\nTCCard\n^\n!Type:CCard\n"
            "D3/1/2024\nT500.00\nPSynthetic Sweep\nL[Checking]\n^\n"
        )
        mapping = {
            "Checking": "assets.checking",
            "Savings": "assets.savings",
            "Card": "liabilities.card",
        }
        body = {"content": content, "account_map": mapping}
        preview = ok(admin_client.post("/import/qif/preview", json=body))
        stats = ok(admin_client.post("/import/qif", json=body))
        assert stats["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}
        assert (stats["imported"], stats["transfers_created"]) == (0, 2)
        assert stats["skipped_zero_amount"] == 0
        assert balances(admin_client) == {
            "assets.checking": Decimal("0"),
            "assets.savings": Decimal("-500.00"),
            "liabilities.card": Decimal("500.00"),
        }
        assert nothing_created(ok(admin_client.post("/import/qif", json=body)))


class TestReviewOfTheFirstRound:
    """Defects an independent review of the first version demonstrated."""

    def test_a_row_amount_that_differs_from_its_linked_line_is_still_one_transfer(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        store.transfer(checking, savings, date(2024, 3, 1), "90.00", payee="Synthetic Move")
        store.sql("UPDATE ZTRANSACTION SET ZAMOUNT = -100 WHERE ZACCOUNT = ?", (checking,))
        path = store.close()

        from purser import qif_import

        parsed = quicken_mac.to_qif_file(quicken_mac.read(path))
        collected = qif_import._collect(parsed, {})
        assert len(collected.groups) == 1, [
            [(leg.qif_name, leg.amount) for leg in g.legs] for g in collected.groups
        ]

        request = {"account_map": {CHECKING: {"create": {}}, SAVINGS: {"create": {}}}}
        preview = ok(post(admin_client, path, request, preview=True))
        assert preview["file"]["amount_mismatches"] == 1
        assert "amount_mismatches" in {w["code"] for w in preview["warnings"]}
        stats = ok(post(admin_client, path, request))
        assert (stats["transfers_created"], stats["split_remainders"]) == (1, 1)
        # One transfer of 90; checking keeps the register's 100.
        assert balances(admin_client) == {
            "assets.example_bank_checking": Decimal("-100.00"),
            "assets.example_bank_savings": Decimal("90.00"),
        }
        assert {r["status"] for r in stats["reconciliation"]} == {"matches"}

    def test_the_whole_row_guard_leaves_no_transfer_timing_in_the_report(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """A CSV of checking alone holds a split paycheck whole (30 December)
        with a 100 line to savings; savings' own row is dated 2 January. The
        data file books savings' side as a one-leg row on 2 January, so
        nothing is booked ahead of its date and 31 December matches."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        salary = store.add_category("Salary", kind="income")
        _, (_, out_line) = store.row(
            checking,
            date(2023, 12, 30),
            "900.00",
            payee="Synthetic Employer",
            status=CLEARED,
            lines=[Line("1000.00", salary), Line("-100.00")],
        )
        _, (in_line,) = store.row(
            savings, date(2024, 1, 2), "100.00", payee="Synthetic Employer", status=CLEARED
        )
        store.link(out_line, in_line)
        path = store.close()
        csv = (
            "Date,Payee,Amount,Category,Memo,Account,Clr\n"
            f"2023-12-30,Synthetic Employer,900.00,Split,,{CHECKING},c\n"
        )
        admin_client.post(
            "/accounts", json={"name": CHECKING, "type": "checking", "path": "assets.checking"}
        )
        ok(
            admin_client.post(
                "/import/csv", json={"content": csv, "account_map": {CHECKING: "assets.checking"}}
            )
        )
        request = {"account_map": {CHECKING: "assets.checking", SAVINGS: {"create": {}}}}
        preview = ok(post(admin_client, path, request, preview=True))
        for entry in preview["reconciliation"]:
            assert all(Decimal(b["transfer_timing"]) == 0 for b in entry["balances"])
        stats = ok(post(admin_client, path, request))
        assert balances(admin_client)["assets.example_bank_savings"] == Decimal("100.00")
        report = {r["file_account"]: r for r in stats["reconciliation"]}
        assert report[SAVINGS]["status"] == "matches", report[SAVINGS]
        assert report[CHECKING]["status"] == "matches", report[CHECKING]
        # Savings' register starts on 2 January: there is no 2023 point at
        # all, because nothing of it is booked in 2023.
        assert [(b["as_of"], b["transfer_timing"]) for b in report[SAVINGS]["balances"]] == [
            ("2024-01-02", "0.0000")
        ]

    def test_a_leg_that_dedups_against_its_own_one_leg_row_has_no_transfer_timing(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Savings was imported alone first, so its side of the transfer is a
        one-leg row on its own date. Importing again with checking mapped but
        its side after its cutoff finds that row and creates no transfer;
        savings must not be reported as holding one booked on checking's
        earlier date. (With checking's side imported too, the transfer is
        completed instead, #849: TestStagedImports.)"""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        store.transfer(
            checking,
            savings,
            date(2023, 12, 30),
            "100.00",
            target_day=date(2024, 1, 2),
            payee="Synthetic Move",
        )
        path = store.close()
        first = ok(
            post(admin_client, path, {"account_map": {CHECKING: None, SAVINGS: {"create": {}}}})
        )
        assert first["one_leg_transfers"] == 1
        second = ok(
            post(
                admin_client,
                path,
                {
                    "account_map": {
                        CHECKING: {"create": {}},
                        SAVINGS: "assets.example_bank_savings",
                    },
                    "account_options": {CHECKING: {"cutoff": "2023-12-30"}},
                },
            )
        )
        assert second["transfers_created"] == 0
        report = {r["file_account"]: r for r in second["reconciliation"]}
        assert report[SAVINGS]["status"] == "matches"
        assert [(b["as_of"], b["transfer_timing"]) for b in report[SAVINGS]["balances"]] == [
            ("2024-01-02", "0.0000")
        ]

        # And a transfer the ledger does hold as two legs keeps its timing on
        # a re-import, where nothing is created: it is found by its hash.
        fresh_store = QuickenStore(tmp_path / "other")
        a = fresh_store.add_account("Example Card", "CREDITCARD")
        b = fresh_store.add_account("Example Wallet", "CASH")
        fresh_store.transfer(
            b, a, date(2023, 12, 30), "40.00", target_day=date(2024, 1, 2), payee="Synthetic Move"
        )
        other = fresh_store.close()
        ok(
            post(
                admin_client,
                other,
                {"account_map": {"Example Card": {"create": {}}, "Example Wallet": {"create": {}}}},
            )
        )
        again = ok(
            post(
                admin_client,
                other,
                {
                    "account_map": {
                        "Example Card": "liabilities.example_card",
                        "Example Wallet": "assets.example_wallet",
                    }
                },
            )
        )
        assert nothing_created(again)
        card = next(r for r in again["reconciliation"] if r["file_account"] == "Example Card")
        assert card["status"] == "explained"
        assert card["balances"][0]["transfer_timing"] == "40.0000"

    def test_an_opening_balance_dedups_against_its_qif_form_by_rule(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """QIF spells an opening balance as a transfer to the row's own
        account; the data file as a register row with a payee and a memo. The
        payee here is not "Opening Balance" and there is a memo, so the two
        hashes differ: they are the same row by rule, in both directions."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        store.sql(
            "INSERT INTO ZUSERPAYEE (Z_PK, Z_ENT, ZNAME, ZINTERNALNAME)"
            " VALUES (900, 40, 'Live Opening Balance', 'Live Opening Balance')"
        )
        store.row(
            checking,
            date(2023, 1, 1),
            "750.00",
            payee_pk=900,
            memo="carried over",
            category=store.adjustment_tag,
            datasource="OPENING",
        )
        store.row(checking, date(2023, 1, 9), "-20.00", payee="Synthetic Grocer")
        path = store.close()
        qif = (
            f"!Account\nN{CHECKING}\nTBank\n^\n!Type:Bank\n"
            f"D1/1/2023\nT750.00\nPLive Opening Balance\nMcarried over\nL[{CHECKING}]\n^\n"
            "D1/9/2023\nT-20.00\nPSynthetic Grocer\n^\n"
        )
        admin_client.post(
            "/accounts", json={"name": CHECKING, "type": "checking", "path": "assets.checking"}
        )
        mapping = {CHECKING: "assets.checking"}
        qif_body = {"content": qif, "account_map": mapping}

        first = ok(admin_client.post("/import/qif", json=qif_body))
        assert first["opening_balances"] == 1
        from_file = ok(post(admin_client, path, {"account_map": mapping}))
        assert nothing_created(from_file), from_file
        assert balances(admin_client)["assets.checking"] == Decimal("730.00")

        # The other way round: the data file first, then its QIF form.
        fresh(admin_client, migrated_engine)
        admin_client.post(
            "/accounts", json={"name": CHECKING, "type": "checking", "path": "assets.checking"}
        )
        assert ok(post(admin_client, path, {"account_map": mapping}))["opening_balances"] == 1
        assert nothing_created(ok(admin_client.post("/import/qif", json=qif_body)))
        assert balances(admin_client)["assets.checking"] == Decimal("730.00")

    def test_unreadable_and_deleted_rows_are_warnings_in_the_preview_and_the_result(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        store.row(checking, date(2024, 3, 1), "-10.00", payee="Synthetic Kept")
        gone, _ = store.row(checking, date(2024, 3, 2), "-99.00", payee="Synthetic Deleted")
        store.delete(gone)
        dateless, _ = store.row(checking, date(2024, 3, 3), "-5.00", payee="Synthetic No Date")
        store.sql(
            "UPDATE ZTRANSACTION SET ZENTEREDDATE = NULL, ZPOSTEDDATE = NULL WHERE Z_PK = ?",
            (dateless,),
        )
        homeless, _ = store.row(checking, date(2024, 3, 4), "-6.00", payee="Synthetic No Account")
        store.sql("UPDATE ZTRANSACTION SET ZACCOUNT = 4242 WHERE Z_PK = ?", (homeless,))
        path = store.close()
        request = {"account_map": {CHECKING: {"create": {}}}}
        preview = ok(post(admin_client, path, request, preview=True))
        warnings = {w["code"]: w for w in preview["warnings"]}
        assert (warnings["unreadable_rows"]["count"], warnings["deleted_rows"]["count"]) == (2, 1)
        assert "not imported" in warnings["unreadable_rows"]["message"]
        assert preview["file"]["unreadable_rows"] == 2
        stats = ok(post(admin_client, path, request))
        assert {w["code"] for w in stats["warnings"]} == {"unreadable_rows", "deleted_rows"}
        assert stats["imported"] == 1

    def test_an_unknown_quicken_type_must_be_given_a_type(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        odd = store.add_account("Example New Kind", "SOMETHINGNEW")
        plan = store.add_account("Example Education Plan", "EDUCATIONSAVINGS529")
        store.row(odd, date(2024, 3, 1), "-10.00", payee="Synthetic A")
        store.investment(plan, date(2024, 3, 1), "-500.00")
        store.row(plan, date(2024, 3, 2), "500.00", payee="Synthetic Contribution")
        path = store.close()
        preview = ok(post(admin_client, path, preview=True))
        by_name = {a["name"]: a for a in preview["accounts"]}
        new_kind = by_name["Example New Kind"]
        assert (new_kind["suggested_type"], new_kind["type"], new_kind["suggested_path"]) == (
            None,
            "unknown",
            None,
        )
        assert "unknown_account_types" in {w["code"] for w in preview["warnings"]}
        # It holds investment transactions: an investment account, left out
        # by default like any other, its cash row included.
        education = by_name["Example Education Plan"]
        assert (education["investment"], education["suggested_type"]) == (True, "brokerage")
        assert education["counts"]["skipped_investment"] == 2

        for preview_only in (True, False):
            refused = post(
                admin_client,
                path,
                {"account_map": {"Example New Kind": {"create": {}}}},
                preview=preview_only,
            )
            assert refused.status_code == 422
            assert "without a type" in refused.json()["detail"]
        assert transaction_count(migrated_engine) == 0
        stats = ok(
            post(
                admin_client,
                path,
                {"account_map": {"Example New Kind": {"create": {"type": "cash"}}}},
            )
        )
        assert stats["accounts_created"] == ["assets.example_new_kind"]
        assert (stats["imported"], stats["skipped_investment"]) == (1, 2)

    def test_an_upload_waits_in_a_private_directory_and_leftovers_are_swept(
        self, admin_client: TestClient, data_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        import stat

        from purser.api import quicken as api_quicken

        directory = api_quicken.uploads_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        seen: list[Path] = []
        read = quicken_mac.read

        def spy(path: Path, **kwargs: Any) -> quicken_mac.QuickenFile:
            # In the server's own process (#1029): no child reads it.
            seen.append(path)
            assert path.parent == directory and kwargs == {"standalone": True}
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            return read(path, **kwargs)

        monkeypatch.setattr(quicken_mac, "read", spy)
        ok(post(admin_client, data_file, preview=True))
        (used,) = seen
        assert not used.exists()  # deleted before the response

        # A file a dead request left: swept at startup once it is old enough.
        stale = directory / "upload-left-behind.sqlite"
        stale.write_bytes(b"x")
        fresh_file = directory / "upload-in-use.sqlite"
        fresh_file.write_bytes(b"x")
        old = stale.stat().st_mtime - 2 * 3600
        os.utime(stale, (old, old))
        try:
            assert api_quicken.sweep_uploads() >= 1
            assert not stale.exists() and fresh_file.exists()
        finally:
            fresh_file.unlink(missing_ok=True)

    def test_a_start_with_no_other_app_sweeps_every_leftover(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A restart straight after a crash (#878): when no other running app
        holds the directory's lock, every file left there goes, however new.
        While another one holds it, a new file is someone's upload and stays."""
        import fcntl
        import os
        import tempfile

        from purser.api import quicken as api_quicken

        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        monkeypatch.setattr(api_quicken, "_in_use", None)
        directory = api_quicken.uploads_dir()
        left = directory / "upload-left-by-a-crash.sqlite"
        left.write_bytes(b"x")
        other = os.open(directory / api_quicken._LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(other, fcntl.LOCK_SH)  # another app is running
            assert api_quicken.sweep_uploads() == 0
            assert left.exists()
        finally:
            os.close(other)
        assert api_quicken._in_use is not None  # this app now holds it too
        os.close(api_quicken._in_use)
        monkeypatch.setattr(api_quicken, "_in_use", None)
        try:
            assert api_quicken.sweep_uploads() == 1  # alone
            assert not left.exists()
            assert sorted(p.name for p in directory.iterdir()) == [api_quicken._LOCK]
        finally:
            if api_quicken._in_use is not None:
                os.close(api_quicken._in_use)

    def test_a_write_ahead_log_upload_carries_a_warning(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        store.db.commit()
        store.db.execute("PRAGMA journal_mode = WAL")
        account = store.add_account(CHECKING)
        store.row(account, date(2024, 3, 1), "-10.00", payee="Synthetic A")
        preview = ok(post(admin_client, store.close(), preview=True))
        (warning,) = [w for w in preview["warnings"] if w["code"] == "wal_standalone"]
        assert "data-wal" in warning["message"]


class TestOldUnclearedRows:
    """A per-request rule for rows the file marks uncleared and dates long
    ago. Default: unchanged, they land expected."""

    @pytest.fixture
    def old_file(self, tmp_path: Path) -> Path:
        """A card closed years ago: three cleared rows, an old charge that
        never cleared and its old never-cleared refund, an old uncleared
        transfer from checking, and one uncleared row from yesterday."""
        store = QuickenStore(tmp_path / "data")
        card = store.add_account(CARD, "CREDITCARD", closed_on=date(2016, 6, 30))
        checking = store.add_account(CHECKING)
        store.row(card, date(2015, 3, 1), "-50.00", payee="Synthetic Grocer", status=RECONCILED)
        store.row(card, date(2015, 3, 9), "50.00", payee="Synthetic Payment", status=RECONCILED)
        store.row(card, date(2015, 4, 1), "-30.00", payee="Synthetic Kiosk", status=UNCLEARED)
        store.row(card, date(2015, 4, 9), "30.00", payee="Synthetic Refund", status=UNCLEARED)
        store.row(checking, date(2015, 1, 1), "500.00", payee="Synthetic Employer", status=CLEARED)
        store.transfer(
            checking, card, date(2015, 5, 1), "20.00", payee="Synthetic Move", status=UNCLEARED
        )
        store.row(card, date(2015, 5, 2), "-20.00", payee="Synthetic Kiosk", status=RECONCILED)
        store.row(
            checking,
            today() - timedelta(days=1),
            "-45.00",
            payee="Synthetic Plumber",
            status=UNCLEARED,
        )
        return store.close()

    REQUEST: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        "account_map": {CARD: {"create": {}}, CHECKING: {"create": {}}},
        "close_closed": True,
    }

    def test_by_default_every_uncleared_row_lands_expected_however_old(
        self, admin_client: TestClient, old_file: Path
    ) -> None:
        stats = ok(post(admin_client, old_file, self.REQUEST))
        # Four rows: the charge, the refund, both legs of the transfer, the plumber.
        assert stats["uncleared"] == 5
        assert (stats["old_uncleared_posted"], stats["skipped_old_uncleared"]) == (0, 0)
        # The old expected rows keep the closed card open.
        assert stats["closed"] == []
        (left,) = stats["left_open"]
        assert (left["file_account"], left["reason"]) == (CARD, "balance")

    def test_post_lands_old_uncleared_rows_posted_and_the_card_closes(
        self, admin_client: TestClient, old_file: Path
    ) -> None:
        request = {**self.REQUEST, "uncleared_older_than": {"days": 365, "action": "post"}}
        preview = ok(post(admin_client, old_file, request, preview=True))
        counts = {a["name"]: a["counts"] for a in preview["accounts"]}
        assert counts[CARD]["old_uncleared_posted"] == 3  # charge, refund, its transfer leg
        assert counts[CHECKING]["old_uncleared_posted"] == 1  # the transfer's other leg
        assert (counts[CARD]["uncleared"], counts[CHECKING]["uncleared"]) == (0, 1)
        stats = ok(post(admin_client, old_file, request))
        assert stats["per_account"] == counts
        assert (stats["old_uncleared_posted"], stats["uncleared"]) == (4, 1)
        # Yesterday's row is not old: it still waits as expected.
        expected = admin_client.get(
            "/transactions", params={"status": "expected", "include_collapsed": True}
        ).json()
        assert [t["payee"] for t in expected["items"]] == ["Synthetic Plumber"]
        assert balances(admin_client) == {
            "assets.example_bank_checking": Decimal("480.00"),
            "liabilities.example_card": Decimal("0.00"),
        }
        assert [c["file_account"] for c in stats["closed"]] == [CARD]
        report = {r["file_account"]: r for r in stats["reconciliation"]}
        assert report[CARD]["status"] == "matches"
        assert report[CHECKING]["status"] == "explained"  # the plumber, still uncleared

    def test_leave_out_does_not_import_them_and_the_report_says_how_much(
        self, admin_client: TestClient, old_file: Path, migrated_engine: Engine
    ) -> None:
        request = {**self.REQUEST, "uncleared_older_than": {"days": 365, "action": "leave_out"}}
        preview = ok(post(admin_client, old_file, request, preview=True))
        counts = {a["name"]: a["counts"] for a in preview["accounts"]}
        assert counts[CARD]["skipped_old_uncleared"] == 3
        assert counts[CHECKING]["skipped_old_uncleared"] == 1
        left_out = {r["file_account"]: r["left_out"] for r in preview["reconciliation"]}
        assert left_out[CARD]["old_uncleared"] == {"rows": 3, "total": "20.0000"}
        assert left_out[CHECKING]["old_uncleared"] == {"rows": 1, "total": "-20.0000"}

        stats = ok(post(admin_client, old_file, request))
        assert stats["per_account"] == counts
        assert (stats["skipped_old_uncleared"], stats["transfers_created"]) == (4, 0)
        assert balances(admin_client) == {
            "assets.example_bank_checking": Decimal("500.00"),
            "liabilities.example_card": Decimal("-20.00"),
        }
        report = {r["file_account"]: r for r in stats["reconciliation"]}
        # The card differs from Quicken by exactly what was left out, and the
        # report says so instead of calling it unexplained.
        last = report[CARD]["balances"][-1]
        assert (last["difference"], last["skipped_uncleared"], last["unexplained"]) == (
            "-20.0000",
            "20.0000",
            "0.0000",
        )
        assert report[CARD]["status"] == "explained"
        # The card holds a balance now, so it stays open and is reported.
        (left,) = stats["left_open"]
        assert (left["file_account"], left["reason"], left["balance"]) == (
            CARD,
            "balance",
            "-20.0000",
        )
        # The same request again: nothing new, the same rows left out.
        again = ok(
            post(
                admin_client,
                old_file,
                {
                    **request,
                    "account_map": {
                        CARD: "liabilities.example_card",
                        CHECKING: "assets.example_bank_checking",
                    },
                },
            )
        )
        assert nothing_created(again) and again["skipped_old_uncleared"] == 4

    def test_post_also_posts_what_an_earlier_import_left_expected(
        self, admin_client: TestClient, old_file: Path
    ) -> None:
        ok(post(admin_client, old_file, {**self.REQUEST, "close_closed": False}))
        mapped = {
            "account_map": {
                CARD: "liabilities.example_card",
                CHECKING: "assets.example_bank_checking",
            },
            "uncleared_older_than": {"days": 365, "action": "post"},
            "close_closed": True,
        }
        stats = ok(post(admin_client, old_file, mapped))
        assert nothing_created({**stats, "promoted": 0})
        assert stats["promoted"] == 4  # the charge, the refund, both transfer legs
        assert balances(admin_client)["liabilities.example_card"] == Decimal("0.00")
        assert [c["file_account"] for c in stats["closed"]] == [CARD]

    def test_a_bad_rule_is_refused(self, admin_client: TestClient, old_file: Path) -> None:
        for rule in (
            {"days": -1, "action": "post"},
            {"days": 30, "action": "forget"},
            {"days": 30},
        ):
            for preview in (True, False):
                resp = post(
                    admin_client,
                    old_file,
                    {**self.REQUEST, "uncleared_older_than": rule},
                    preview=preview,
                )
                assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Rows of one import, staged imports, an earlier CSV import, the report's
# causes (#848, #849, #851, #858)
# ---------------------------------------------------------------------------

harness = test_feed.harness
feed_env = test_feed.feed_env

BOTH_EXISTING = {
    CHECKING: "assets.example_bank_checking",
    SAVINGS: "assets.example_bank_savings",
}


def void_rows(engine: Engine) -> list[tuple[Any, ...]]:
    """Every void transaction as (date, superseded by a live transfer?)."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT t.date, s.status FROM transactions t"
                " LEFT JOIN transactions s ON s.id = t.superseded_by"
                " WHERE t.status = 'void' ORDER BY t.date"
            )
        ).all()
    return [tuple(row) for row in rows]


def report_of(result: dict[str, Any]) -> dict[str, Any]:
    return {entry["file_account"]: entry for entry in result["reconciliation"]}


class TestRowsOfOneImport:
    """#848: the auto-link pass never absorbs a row of an import into a
    transfer of the same import; the file counts both."""

    def store_with_a_second_transfer_row(self, path: Path) -> Path:
        store = QuickenStore(path)
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        day = date(2024, 3, 4)
        store.transfer(checking, savings, day, "800.00", payee="Transfer to savings")
        # Filed as a transfer in Quicken, with no link: an ordinary row in
        # savings' register, which Quicken's balance counts.
        store.row(
            savings, day, "800.00", payee="Transfer from checking", category=store.transfer_tag
        )
        return store.close()

    def test_a_row_beside_a_transfer_of_the_same_import_is_never_absorbed(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.store_with_a_second_transfer_row(tmp_path / "data")
        request = {"account_map": {CHECKING: {"create": {}}, SAVINGS: {"create": {}}}}
        stats = ok(post(admin_client, path, request))
        assert (stats["imported"], stats["transfers_created"]) == (1, 1)
        assert stats["transfers_absorbed"] == 0
        assert void_rows(migrated_engine) == []
        expected = {
            "assets.example_bank_checking": Decimal("-800.00"),
            "assets.example_bank_savings": Decimal("1600.00"),
        }
        assert balances(admin_client) == expected
        assert {name: r["status"] for name, r in report_of(stats).items()} == {
            CHECKING: "matches",
            SAVINGS: "matches",
        }

        # Every later pass leaves them alone too: the next import's and the
        # daily sweep's, which run in transactions of their own.
        again = ok(post(admin_client, path, {"account_map": BOTH_EXISTING}))
        assert nothing_created(again) and again["transfers_absorbed"] == 0
        from purser import db, transfers

        with db.get_sessionmaker()() as session:
            assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
            session.commit()
        assert balances(admin_client) == expected
        assert void_rows(migrated_engine) == []

    def test_a_row_of_a_later_import_is_still_absorbed(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The bank's own line for the transfer, from a download imported
        afterwards, is what absorb is for: it is claimed as before."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        store.transfer(checking, savings, date(2024, 3, 4), "800.00", payee="Transfer to savings")
        request = {"account_map": {CHECKING: {"create": {}}, SAVINGS: {"create": {}}}}
        ok(post(admin_client, store.close(), request))
        csv = (
            "Date,Payee,Amount,Category,Memo,Account,Clr\n"
            f"2024-03-05,Transfer from checking,800.00,,,{SAVINGS},c\n"
        )
        mapping = {SAVINGS: "assets.example_bank_savings"}
        stats = ok(admin_client.post("/import/csv", json={"content": csv, "account_map": mapping}))
        assert (stats["imported"], stats["transfers_absorbed"]) == (1, 1)
        assert balances(admin_client)["assets.example_bank_savings"] == Decimal("800.00")


class TestStagedImports:
    """#849: an account imported later receives its side of the transfers an
    earlier import booked one-legged: the earlier row becomes the transfer."""

    REQUEST: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        "account_map": {CHECKING: "assets.example_bank_checking", CARD: {"create": {}}}
    }

    def card_payment(self, path: Path, *, status: int = RECONCILED) -> Path:
        store = QuickenStore(path)
        checking = store.add_account(CHECKING)
        card = store.add_account(CARD, "CREDITCARD")
        store.row(checking, date(2023, 12, 1), "1000.00", payee="Synthetic Deposit")
        store.transfer(
            checking,
            card,
            date(2023, 12, 30),
            "200.00",
            target_day=date(2024, 1, 2),
            payee="Card payment",
            status=status,
        )
        return store.close()

    def test_a_later_import_completes_a_transfer_booked_one_legged(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.card_payment(tmp_path / "data")
        first = ok(
            post(admin_client, path, {"account_map": {CHECKING: {"create": {}}, CARD: None}})
        )
        assert first["one_leg_transfers"] == 1

        preview = ok(post(admin_client, path, self.REQUEST, preview=True))
        counts = {a["name"]: a["counts"] for a in preview["accounts"]}
        assert (counts[CARD]["transfers"], counts[CARD]["skipped_dedup"]) == (1, 0)
        assert (counts[CHECKING]["completed_transfers"], counts[CHECKING]["skipped_dedup"]) == (
            1,
            1,  # the deposit
        )
        stats = ok(post(admin_client, path, self.REQUEST))
        assert stats["per_account"] == counts
        assert (stats["transfers_created"], stats["completed_transfers"]) == (1, 1)
        assert stats["transfers_absorbed"] == 0  # the import's own absorb, not the pass's

        # One transfer, on the earlier side's date, and the one-leg row it
        # replaced, void and linked to it (unlink would bring it back).
        assert sorted((row[1], row[3]) for row in ledger(migrated_engine)) == [
            (
                date(2023, 12, 1),
                "assets.example_bank_checking=1000.0000 income.uncategorized=-1000.0000",
            ),
            (
                date(2023, 12, 30),
                "assets.example_bank_checking=-200.0000 liabilities.example_card=200.0000",
            ),
        ]
        assert void_rows(migrated_engine) == [(date(2023, 12, 30), "posted")]
        assert balances(admin_client) == {
            "assets.example_bank_checking": Decimal("800.00"),
            "liabilities.example_card": Decimal("200.00"),
        }
        report = report_of(stats)
        assert report[CHECKING]["status"] == "matches"
        # The card's register has the payment in January, the ledger in
        # December: timing, as for any transfer whose sides are dated apart.
        assert report[CARD]["status"] == "explained"

        # Idempotent: the same request, and the first one, create nothing.
        before = ledger(migrated_engine)
        mapped = {
            "account_map": {
                CHECKING: "assets.example_bank_checking",
                CARD: "liabilities.example_card",
            }
        }
        assert nothing_created(ok(post(admin_client, path, mapped)))
        alone = {"account_map": {CHECKING: "assets.example_bank_checking", CARD: None}}
        assert nothing_created(ok(post(admin_client, path, alone)))
        assert ledger(migrated_engine) == before

    def test_an_investment_account_mapped_later_receives_its_contributions(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The register import leaves an investment account out (decision
        84); mapping it in a later run completes the contributions."""
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        brokerage = store.add_account("Example Brokerage", "BROKERAGENORMAL")
        store.transfer(checking, brokerage, date(2024, 5, 1), "300.00", payee="Contribution")
        path = store.close()
        ok(post(admin_client, path, {"account_map": {CHECKING: {"create": {}}}}))
        request = {
            "account_map": {
                CHECKING: "assets.example_bank_checking",
                "Example Brokerage": {"create": {"type": "brokerage"}},
            }
        }
        stats = ok(post(admin_client, path, request))
        assert (stats["transfers_created"], stats["completed_transfers"]) == (1, 1)
        assert balances(admin_client)["assets.example_bank_checking"] == Decimal("-300.00")
        assert nothing_created(
            ok(
                post(
                    admin_client,
                    path,
                    request
                    | {
                        "account_map": {
                            CHECKING: "assets.example_bank_checking",
                            "Example Brokerage": "assets.example_brokerage",
                        }
                    },
                )
            )
        )

    def test_a_one_leg_row_that_cannot_be_completed_is_counted_where_it_is_missing(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The checking side is uncleared, so its one-leg row is expected: a
        forecast item, not a booked bank line, and not completed. The card's
        side is then not booked, and the preview says so."""
        path = self.card_payment(tmp_path / "data", status=UNCLEARED)
        ok(post(admin_client, path, {"account_map": {CHECKING: {"create": {}}, CARD: None}}))
        preview = ok(post(admin_client, path, self.REQUEST, preview=True))
        counts = {a["name"]: a["counts"] for a in preview["accounts"]}
        assert counts[CARD]["transfers_left_one_leg"] == 1
        assert counts[CARD]["skipped_dedup"] == 1
        assert counts[CHECKING]["completed_transfers"] == 0
        stats = ok(post(admin_client, path, self.REQUEST))
        assert stats["per_account"] == counts
        assert (stats["transfers_created"], stats["transfers_left_one_leg"]) == (0, 1)
        assert balances(admin_client)["liabilities.example_card"] == Decimal("0")


class TestAnEarlierImportInAnotherShape:
    """#851: the preview says when the ledger already holds rows in months
    the import adds to and those months would then not match the file, as
    after a CSV import that held a split one row per line."""

    def paycheck(self, path: Path, *, with_bonus: bool = False) -> Path:
        store = QuickenStore(path)
        checking = store.add_account(CHECKING)
        savings = store.add_account(SAVINGS, "SAVINGS")
        salary = store.add_category("Salary", kind="income")
        tax = store.add_category("Tax")
        grocer = store.add_category("Groceries")
        day = date(2024, 2, 15)
        _, (_, _, out_line) = store.row(
            checking,
            day,
            "2000.00",
            payee="Synthetic Employer",
            lines=[Line("3000.00", salary), Line("-700.00", tax), Line("-300.00")],
        )
        _, (in_line,) = store.row(savings, day, "300.00", payee="Synthetic Employer")
        store.link(out_line, in_line)
        store.row(checking, date(2024, 3, 1), "-50.00", payee="Synthetic Grocer", category=grocer)
        if with_bonus:
            store.row(checking, date(2024, 3, 9), "75.00", payee="Synthetic Bonus", category=salary)
        return store.close()

    def test_a_split_held_one_row_per_line_is_reported_before_the_commit(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        csv = (
            "Date,Payee,Amount,Category,Memo,Account,Clr\n"
            f"2024-02-15,Synthetic Employer,3000.00,Salary,,{CHECKING},R\n"
            f"2024-02-15,Synthetic Employer,-700.00,Tax,,{CHECKING},R\n"
            f"2024-02-15,Synthetic Employer,-300.00,Savings,,{CHECKING},R\n"
            f"2024-03-01,Synthetic Grocer,-50.00,Groceries,,{CHECKING},R\n"
        )
        admin_client.post(
            "/accounts", json={"name": CHECKING, "type": "checking", "path": "assets.checking"}
        )
        mapping = {CHECKING: "assets.checking"}
        ok(admin_client.post("/import/csv", json={"content": csv, "account_map": mapping}))

        request = {"account_map": {CHECKING: "assets.checking", SAVINGS: {"create": {}}}}
        path = self.paycheck(tmp_path / "data")
        preview = ok(post(admin_client, path, request, preview=True))
        # February would hold the CSV's three rows and the split again.
        expected = [
            {
                "file_accounts": [CHECKING],
                "account": {
                    "id": preview["overlaps"][0]["account"]["id"],
                    "path": "assets.checking",
                },
                "rows": 2,  # the split's category part and its transfer line
                "held_rows": 3,
                "months": [
                    {"month": "2024-02", "rows": 2, "held_rows": 3, "difference": "2000.0000"}
                ],
                # The first row the account holds there: the cutoff that
                # leaves February to the CSV's rows.
                "cutoff": "2024-02-15",
            }
        ]
        assert preview["overlaps"] == expected
        cut = {**request, "account_options": {CHECKING: {"cutoff": expected[0]["cutoff"]}}}
        assert ok(post(admin_client, path, cut, preview=True))["overlaps"] == []
        warning = next(w for w in preview["warnings"] if w["code"] == "overlapping_import")
        assert warning["count"] == 2
        assert "one row per line" in warning["message"]
        # March's row is the same row in both forms: found by its hash, no
        # overlap. The commit repeats what it was told before writing.
        stats = ok(post(admin_client, path, request))
        assert stats["overlaps"] == expected
        assert any(w["code"] == "overlapping_import" for w in stats["warnings"])

    def test_new_rows_in_months_that_then_match_the_file_are_not_reported(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        request = {"account_map": {CHECKING: {"create": {}}, SAVINGS: {"create": {}}}}
        first = ok(post(admin_client, self.paycheck(tmp_path / "first"), request))
        assert first["overlaps"] == []
        # Quicken gained a row since: March holds the grocer row already and
        # comes out matching the file with the new one.
        mapped = {"account_map": BOTH_EXISTING}
        later = self.paycheck(tmp_path / "later", with_bonus=True)
        preview = ok(post(admin_client, later, mapped, preview=True))
        assert preview["overlaps"] == []
        assert not any(w["code"] == "overlapping_import" for w in preview["warnings"])
        assert ok(post(admin_client, later, mapped))["imported"] == 1


class TestReportCauses:
    """#858: the report names what the importer knows (the auto-link pass
    moving a row, a feed account's starting balance) and compares on the day
    before the cutoff and the day before the feed."""

    def test_a_row_the_auto_link_pass_moves_to_another_date_is_transfer_timing(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Checking's payment of 2 January is linked to the card's side of 30
        December, after the card's cutoff, which the card already holds as a
        bank row. The one-leg checking row and that bank row are merged, on
        30 December."""
        for name, type_, path in ((CARD, "credit_card", "liabilities.example_card"),):
            admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        csv = (
            "Date,Payee,Amount,Category,Memo,Account,Clr\n"
            f"2023-12-30,Payment thank you,200.00,,,{CARD},c\n"
        )
        ok(
            admin_client.post(
                "/import/csv",
                json={"content": csv, "account_map": {CARD: "liabilities.example_card"}},
            )
        )
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        card = store.add_account(CARD, "CREDITCARD")
        store.row(checking, date(2023, 11, 1), "500.00", payee="Synthetic Deposit")
        store.transfer(
            checking,
            card,
            date(2024, 1, 2),
            "200.00",
            target_day=date(2023, 12, 30),
            payee="Card payment",
        )
        request = {
            "account_map": {CHECKING: {"create": {}}, CARD: "liabilities.example_card"},
            "account_options": {CARD: {"cutoff": "2023-12-30"}},
        }
        stats = ok(post(admin_client, store.close(), request))
        assert (stats["one_leg_transfers"], stats["transfers_auto_linked"]) == (1, 1)
        year_end = next(
            b for b in report_of(stats)[CHECKING]["balances"] if b["as_of"] == "2023-12-31"
        )
        assert Decimal(year_end["file_balance"]) == Decimal("500.00")
        assert Decimal(year_end["ledger_balance"]) == Decimal("300.00")
        assert Decimal(year_end["transfer_timing"]) == Decimal("-200.00")
        assert Decimal(year_end["unexplained"]) == 0
        assert report_of(stats)[CHECKING]["status"] == "explained"

    @pytest.mark.parametrize(
        ("opening", "status", "at_the_feed"),
        [("4000.00", "explained", "0.0000"), ("3990.00", "differs", "10.0000")],
    )
    def test_a_feed_accounts_starting_balance_is_named_and_checked_on_the_day_before_the_feed(
        self,
        harness: test_feed.FeedHarness,
        tmp_path: Path,
        opening: str,
        status: str,
        at_the_feed: str,
    ) -> None:
        """The feed holds three rows from 20 days ago and a bank balance of
        5000.00, so the account's starting balance is 4152.34 (decision 123).
        Quicken's history before the cutoff lands under it, and the entry
        gives way to exactly that history, keeping what the rows between the
        cutoff and the feed's first row hold. Named on every date, it leaves
        nothing unexplained; on the day before the feed the ledger is the
        bank's balance, and the file is compared with it there: a file that
        is 10.00 short of the bank differs there and nowhere else."""
        from tests import test_starting_balance as starting

        _, mapped = starting._mapped(harness, starting=True)
        horizon = today() - timedelta(days=20)
        cutoff = horizon - timedelta(days=3)
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        store.opening(checking, today() - timedelta(days=400), opening)
        store.row(checking, today() - timedelta(days=100), "100.00", payee="Synthetic Refund")
        store.row(checking, cutoff, "30.00", payee="Synthetic Refund")
        store.row(checking, horizon - timedelta(days=1), "22.34", payee="Synthetic Refund")
        request = {
            "account_map": {CHECKING: "assets.checking"},
            "account_options": {CHECKING: {"cutoff": cutoff.isoformat()}},
        }
        stats = ok(post(harness.client, store.close(), request))
        (entry,) = stats["reconciliation"]
        points = {b["kind"]: b for b in entry["balances"]}
        gap = Decimal("52.34")  # the rows from the cutoff to the feed's first row
        short = Decimal(at_the_feed)
        for kind in ("last_row", "day_before_cutoff"):
            assert Decimal(points[kind]["starting_balance"]) == gap + short, kind
            assert Decimal(points[kind]["difference"]) == gap + short, kind
            assert Decimal(points[kind]["unexplained"]) == 0, kind
        assert points["day_before_cutoff"]["as_of"] == (cutoff - timedelta(days=1)).isoformat()
        feed = points["day_before_feed"]
        assert feed["as_of"] == (horizon - timedelta(days=1)).isoformat()
        assert Decimal(feed["ledger_balance"]) == starting.BANK - starting.ROWS_SUM
        assert Decimal(feed["file_balance"]) == starting.BANK - starting.ROWS_SUM - short
        assert Decimal(feed["starting_balance"]) == 0
        assert feed["unexplained"] == at_the_feed
        assert entry["status"] == status
        assert entry["left_out"]["cutoff"] == {"rows": 2, "total": "52.3400"}
        assert mapped["account_id"] == entry["account"]["id"]


class TestWithTheInvestmentHalf:
    """The register import with its investment half in one request (#833):
    that half books the transfers between two investment accounts and the
    investment accounts' other cash, the register half the transfers with a
    register account. Both run in one transaction, so all their rows share
    one ``created_at``: the absorb guard (#848) must keep every one of them
    out of the register half's transfers, and completing a one-leg row of an
    earlier run (#849) must not book anything the investment half books."""

    DAY = date(2024, 4, 2)

    def whole_file(self, path: Path) -> Path:
        from tests import quicken_investment_store as invest

        store = invest.InvestmentStore(path)
        checking = store.add_account(CHECKING, "CHECKING")
        first = store.add_account("Example Brokerage One")
        second = store.add_account("Example Brokerage Two")
        left_out = store.add_account("Example Old Plan", "RETIREMENT401K")
        store.add_cash(checking, date(2024, 1, 2), "5000.00", payee="Synthetic Deposit")
        # Register to investment: the register half's, both sides.
        store.add_transfer(checking, first, self.DAY, "1000.00")
        # The same amount, the same day, into the same account from an
        # investment account the request leaves out: the investment half's
        # one-leg row "Transfer: Example Old Plan", a candidate for the
        # register transfer's open side on the first account.
        store.add_transfer(left_out, first, self.DAY, "1000.00")
        # Investment to investment: the investment half's transfer.
        store.add_transfer(first, second, self.DAY + timedelta(days=2), "300.00")
        return store.close()

    REQUEST: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        "account_map": {
            CHECKING: {"create": {}},
            "Example Brokerage One": {"create": {"type": "brokerage"}},
            "Example Brokerage Two": {"create": {"type": "brokerage"}},
        },
        "investments": {},
    }
    AGAIN: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        "account_map": {
            CHECKING: "assets.example_bank_checking",
            "Example Brokerage One": "assets.example_brokerage_one",
            "Example Brokerage Two": "assets.example_brokerage_two",
        },
        "investments": {},
    }
    CASH = {  # noqa: RUF012 - read-only test data
        "assets.example_bank_checking": Decimal("4000.0000"),
        "assets.example_brokerage_one": Decimal("1700.0000"),  # 1000 + 1000 - 300
        "assets.example_brokerage_two": Decimal("300.0000"),
    }

    @staticmethod
    def cash(engine: Engine) -> dict[str, Decimal]:
        """Each real account's postings, live rows only (a brokerage's
        balance adds holdings; these accounts hold none)."""
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT a.path::text, sum(p.amount) FROM postings p"
                    " JOIN transactions t ON t.id = p.transaction_id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE t.status <> 'void' AND NOT a.is_virtual"
                    " AND a.path::text NOT LIKE 'equity.%' GROUP BY 1"
                )
            ).all()
        return {path: Decimal(total) for path, total in rows}

    @staticmethod
    def nightly() -> dict[str, int]:
        """The daily sweep's auto-link pass, in a transaction of its own."""
        from purser import db, transfers

        with db.get_sessionmaker()() as session:
            stats = transfers.auto_link_pass(session)
            session.commit()
        return stats

    def test_one_request_neither_absorbs_nor_doubles_the_investment_halfs_rows(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.whole_file(tmp_path / "data")
        result = ok(post(admin_client, path, self.REQUEST))
        assert result["transfers_created"] == 1  # checking to the first brokerage
        assert result["investments"]["cash_rows_recorded"] == 2  # the one-leg row, the transfer
        assert result["transfers_absorbed"] == 0
        assert self.nightly() == {"transfers_absorbed": 0, "transfers_auto_linked": 0}
        assert void_rows(migrated_engine) == []
        assert self.cash(migrated_engine) == self.CASH
        again = ok(post(admin_client, path, self.AGAIN))
        assert nothing_created(again) and again["investments"]["cash_rows_recorded"] == 0
        assert self.cash(migrated_engine) == self.CASH

    def test_a_staged_register_import_is_completed_beside_the_investment_half(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The register import of checking alone first (the investment
        accounts omitted): the transfer to the first brokerage is a one-leg
        row on checking. The whole-file request then completes it, and the
        investment half books its own rows beside it, each once."""
        path = self.whole_file(tmp_path / "data")
        first = ok(post(admin_client, path, {"account_map": {CHECKING: {"create": {}}}}))
        assert first["one_leg_transfers"] == 1
        request = {**self.REQUEST, "account_map": {**self.REQUEST["account_map"]}}
        request["account_map"][CHECKING] = "assets.example_bank_checking"
        preview = ok(post(admin_client, path, request, preview=True))
        counts = {a["name"]: a["counts"] for a in preview["accounts"]}
        assert counts[CHECKING]["completed_transfers"] == 1
        result = ok(post(admin_client, path, request))
        assert (result["transfers_created"], result["completed_transfers"]) == (1, 1)
        assert result["investments"]["cash_rows_recorded"] == 2
        assert self.nightly() == {"transfers_absorbed": 0, "transfers_auto_linked": 0}
        # Only the completed one-leg row is void, absorbed into its transfer.
        assert void_rows(migrated_engine) == [(self.DAY, "posted")]
        assert self.cash(migrated_engine) == self.CASH
        again = ok(post(admin_client, path, self.AGAIN))
        assert nothing_created(again) and again["investments"]["cash_rows_recorded"] == 0
        assert self.cash(migrated_engine) == self.CASH


class TestTheSameRequestAgainWithTheInvestmentHalf:
    """#945, the investment half of #859: a request whose ``create`` entries
    name investment accounts runs again, preview and commit, and each entry
    finds the account its first run created, as a register account's does
    since #886. An account at the path that this import did not create for
    the same file account, as the same kind of account, is still refused."""

    BROKERAGES = ("assets.example_brokerage_one", "assets.example_brokerage_two")
    # The fixture of the issue's reproduction.
    REQUEST = TestWithTheInvestmentHalf.REQUEST
    CASH = TestWithTheInvestmentHalf.CASH
    cash = staticmethod(TestWithTheInvestmentHalf.cash)

    @staticmethod
    def whole_file(path: Path) -> Path:
        return TestWithTheInvestmentHalf().whole_file(path)

    @staticmethod
    def found(preview: dict[str, Any]) -> dict[str, str | None]:
        return {a["name"]: a["found_created"] for a in preview["accounts"]}

    @staticmethod
    def plans(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {
            a["file_account"]: a["plan"]
            for a in result["investments"]["accounts"]
            if a["plan"] is not None
        }

    def test_the_preview_after_the_commit_finds_the_investment_accounts(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.whole_file(tmp_path / "data")
        ok(post(admin_client, path, self.REQUEST))
        written = ledger(migrated_engine)
        preview = ok(post(admin_client, path, self.REQUEST, preview=True))
        found = self.found(preview)
        assert found[CHECKING] == "assets.example_bank_checking"
        assert found["Example Brokerage One"] == "assets.example_brokerage_one"
        assert found["Example Brokerage Two"] == "assets.example_brokerage_two"
        plans = self.plans(preview)
        for name, at in zip(
            ("Example Brokerage One", "Example Brokerage Two"), self.BROKERAGES, strict=True
        ):
            assert plans[name]["account"] == at and plans[name]["will_create"] is None
            assert plans[name]["refusal"] is None
            assert plans[name]["cash"]["rows_to_record"] == 0
        assert preview["investments"]["requires_admin"] is False
        assert ledger(migrated_engine) == written  # a preview writes nothing

    def test_the_commit_after_the_commit_creates_nothing(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.whole_file(tmp_path / "data")
        ok(post(admin_client, path, self.REQUEST))
        written = ledger(migrated_engine)
        again = ok(post(admin_client, path, self.REQUEST))
        assert nothing_created(again) and again["accounts_created"] == []
        assert again["accounts_found"] == sorted(["assets.example_bank_checking", *self.BROKERAGES])
        half = again["investments"]
        assert half["accounts_created"] == [] and half["cash_rows_recorded"] == 0
        assert ledger(migrated_engine) == written
        assert self.cash(migrated_engine) == self.CASH

    def test_some_accounts_found_and_some_created(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The first run creates the checking account alone (the staged
        import above); the whole request then creates all three. Checking is
        found and the two brokerages created, in the preview as in the
        commit, and a third run finds all three."""
        path = self.whole_file(tmp_path / "data")
        ok(post(admin_client, path, {"account_map": {CHECKING: {"create": {}}}}))
        preview = ok(post(admin_client, path, self.REQUEST, preview=True))
        found = self.found(preview)
        assert found[CHECKING] == "assets.example_bank_checking"
        assert found["Example Brokerage One"] is found["Example Brokerage Two"] is None
        plans = self.plans(preview)
        for name, at in zip(
            ("Example Brokerage One", "Example Brokerage Two"), self.BROKERAGES, strict=True
        ):
            assert plans[name]["account"] is None and plans[name]["will_create"]["path"] == at
        result = ok(post(admin_client, path, self.REQUEST))
        assert result["accounts_created"] == list(self.BROKERAGES)
        assert result["accounts_found"] == ["assets.example_bank_checking"]
        assert result["completed_transfers"] == 1
        assert self.cash(migrated_engine) == self.CASH
        written = ledger(migrated_engine)
        preview = ok(post(admin_client, path, self.REQUEST, preview=True))
        assert all(plan["will_create"] is None for plan in self.plans(preview).values())
        again = ok(post(admin_client, path, self.REQUEST))
        assert nothing_created(again) and again["investments"]["cash_rows_recorded"] == 0
        assert ledger(migrated_engine) == written

    @pytest.mark.parametrize("preview", [True, False], ids=["preview", "commit"])
    def test_an_account_this_import_did_not_create_is_refused(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine, preview: bool
    ) -> None:
        """A brokerage account made by hand at the path is someone else's:
        the request never adopts it."""
        path = self.whole_file(tmp_path / "data")
        resp = admin_client.post(
            "/accounts",
            json={
                "name": "Example Brokerage One",
                "type": "brokerage",
                "path": "assets.example_brokerage_one",
            },
        )
        assert resp.status_code == 201, resp.text
        refused = post(admin_client, path, self.REQUEST, preview=preview)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"] == (
            "cannot create 'Example Brokerage One' at assets.example_brokerage_one: an account "
            "is already there. Map the file account to it, or give another path"
        )
        assert ledger(migrated_engine) == []

    @pytest.mark.parametrize("preview", [True, False], ids=["preview", "commit"])
    def test_an_account_of_another_kind_is_refused(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine, preview: bool
    ) -> None:
        """An earlier run created the account for the same file account, but
        as a savings account: a brokerage ``create`` does not find it."""
        path = self.whole_file(tmp_path / "data")
        as_savings = {
            "account_map": {
                CHECKING: {"create": {}},
                "Example Brokerage One": {
                    "create": {"type": "savings", "path": "assets.example_brokerage_one"}
                },
                "Example Brokerage Two": None,
            },
        }
        ok(post(admin_client, path, as_savings))
        written = ledger(migrated_engine)
        refused = post(admin_client, path, self.REQUEST, preview=preview)
        assert refused.status_code == 422, refused.text
        assert (
            "cannot create 'Example Brokerage One' at assets.example_brokerage_one"
            in (refused.json()["detail"])
        )
        assert ledger(migrated_engine) == written


# ---------------------------------------------------------------------------
# Property: any file imports once
# ---------------------------------------------------------------------------

_amounts = st.decimals(min_value=Decimal("-900.00"), max_value=Decimal("900.00"), places=2)


@st.composite
def histories(draw: st.DrawFn) -> list[tuple[str, int, int, Decimal, int, int]]:
    """Rows as (kind, account, day offset, amount, status, other day offset)."""
    rows = []
    for _ in range(draw(st.integers(min_value=1, max_value=12))):
        rows.append(
            (
                draw(st.sampled_from(["flat", "flat", "transfer", "split", "opening"])),
                draw(st.integers(min_value=0, max_value=2)),
                draw(st.integers(min_value=0, max_value=400)),
                draw(_amounts),
                draw(st.sampled_from([UNCLEARED, CLEARED, RECONCILED])),
                draw(st.integers(min_value=0, max_value=5)),
            )
        )
    return rows


@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(history=histories())
def test_any_history_imports_once_and_stays_zero_sum(
    client: TestClient,
    migrated_engine: Engine,
    tmp_path_factory: pytest.TempPathFactory,
    history: list[tuple[str, int, int, Decimal, int, int]],
) -> None:
    """Guardrail 3: re-running the import creates zero rows, whatever the
    file holds, and every transaction it books sums to zero."""
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
    store = QuickenStore(tmp_path_factory.mktemp("history") / "data")
    names = ["Example Checking", "Example Savings", "Example Card"]
    accounts = [
        store.add_account(names[0]),
        store.add_account(names[1], "SAVINGS"),
        store.add_account(names[2], "CREDITCARD"),
    ]
    category = store.add_category("Household")
    start = date(2022, 1, 1)
    for kind, account, offset, amount, status, gap in history:
        day = start + timedelta(days=offset)
        text_amount = str(amount)
        if kind == "transfer" and amount != 0:
            store.transfer(
                accounts[account],
                accounts[(account + 1) % 3],
                day,
                str(abs(amount)),
                target_day=day + timedelta(days=gap),
                payee="Synthetic Move",
                status=status,
            )
        elif kind == "split":
            half = (amount / 2).quantize(Decimal("0.01"))
            store.row(
                accounts[account],
                day,
                text_amount,
                payee="Synthetic Store",
                status=status,
                lines=[Line(str(half), category), Line(str(amount - half))],
            )
        elif kind == "opening":
            store.opening(accounts[account], day, text_amount)
        else:
            store.row(
                accounts[account],
                day,
                text_amount,
                payee="Synthetic Payee",
                status=status,
                category=category,
            )
    path = store.close()
    create = {"account_map": {name: {"create": {}} for name in names}}
    preview = ok(post(client, path, create, preview=True))
    first = ok(post(client, path, create))
    assert first["per_account"] == {
        a["name"]: a["counts"] for a in preview["accounts"] if a["transactions"]
    }
    with migrated_engine.connect() as conn:
        unbalanced = conn.execute(
            text(
                "SELECT count(*) FROM (SELECT transaction_id FROM postings"
                " GROUP BY transaction_id, currency HAVING sum(amount) <> 0) t"
            )
        ).scalar_one()
    assert unbalanced == 0
    before = ledger(migrated_engine)
    mapped = {
        "account_map": {
            a["name"]: a["will_create"]["path"] for a in preview["accounts"] if a["will_create"]
        }
    }
    again = ok(post(client, path, mapped))
    assert nothing_created(again), again
    assert ledger(migrated_engine) == before
    assert today() >= start  # the pinned clock is the only "now" this test reads
