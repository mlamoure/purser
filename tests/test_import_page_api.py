"""What the Import page needs from the import API (issues #820 and #842 item
4, decision 204): every preview returns the request to start from
(`suggested_request`), matches file accounts to Purser accounts by path or
name (`existing_account`), lists each file category in one shape
(`category_details`) with the one existing category of the same name
(`existing_category`), takes `{"create": ...}` and null targets for QIF and
CSV file accounts, and reads null in `category_map` as "No category". Every
name, date and amount is invented."""

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from tests.conftest import reset_db, today
from tests.quicken_store import CLEARED, UNCLEARED, QuickenStore
from tests.test_import_correctness import (
    _PROPERTY_ACCOUNTS,
    _balances,
    _files,
    _render,
    _rows,
    _spelled,
)
from tests.test_quicken_import import balances, ledger, ok, post
from tests.test_quicken_investments import _headers, history  # noqa: F401 - a fixture

QIF = """!Account
NExample Checking
TBank
^
NExample Card
TCCard
^
!Account
NExample Checking
TBank
^
!Type:Bank
D01/05/2024
T1500.00
PSynthetic Employer
LSalary
^
D01/09/2024
T-42.10
PSynthetic Grocer
LFood:Groceries
^
D01/12/2024
T-15.00
PSynthetic Stand
L???
^
D01/20/2024
T-200.00
PSynthetic Card Payment
L[Example Card]
^
!Account
NExample Card
TCCard
^
!Type:CCard
D01/08/2024
T-30.00
PSynthetic Station
LAuto:Fuel
^
D01/15/2024
T12.00
PSynthetic Station
LAuto:Fuel
^
D01/20/2024
T200.00
PSynthetic Card Payment
L[Example Checking]
^
"""

CSV = """Date,Payee,Amount,Category
2024-02-01,Synthetic Employer,900.00,Salary
2024-02-03,Synthetic Grocer,-25.00,Groceries
2024-02-04,Synthetic Cafe,-4.50,Coffee
"""


def _qif(client: TestClient, request: dict[str, Any], *, preview: bool = True) -> Any:
    path = "/import/qif/preview" if preview else "/import/qif"
    return client.post(path, json={"content": QIF, **request})


def _csv(client: TestClient, request: dict[str, Any], *, preview: bool = True) -> Any:
    path = "/import/csv/preview" if preview else "/import/csv"
    return client.post(path, json={"content": CSV, **request})


def _account(preview: dict[str, Any], name: str) -> dict[str, Any]:
    return next(a for a in preview["accounts"] if a["name"] == name)


def _category(preview: dict[str, Any], name: str) -> dict[str, Any]:
    return next(c for c in preview["category_details"] if c["name"] == name)


def _create(client: TestClient, name: str, type_: str, path: str) -> str:
    resp = client.post("/accounts", json={"name": name, "type": type_, "path": path})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _request(suggested: dict[str, Any]) -> dict[str, Any]:
    """The suggested request, to send back: every field the route takes."""
    return {key: value for key, value in suggested.items() if key != "review"}


# ---------------------------------------------------------------------------
# QIF and CSV: accounts matched, created or left out; the request to start from
# ---------------------------------------------------------------------------


class TestQifAccounts:
    def test_a_file_account_matches_by_path_or_by_name(self, admin_client: TestClient) -> None:
        _create(admin_client, "Checking", "checking", "assets.example_checking")
        _create(admin_client, "example card", "credit_card", "liabilities.travel")
        preview = ok(_qif(admin_client, {}))
        checking = _account(preview, "Example Checking")["existing_account"]
        assert (checking["path"], checking["match"], checking["review"]) == (
            "assets.example_checking",
            "path",
            None,
        )
        card = _account(preview, "Example Card")["existing_account"]
        assert (card["path"], card["match"]) == ("liabilities.travel", "name")
        assert preview["suggested_request"]["account_map"] == {
            "Example Checking": "assets.example_checking",
            "Example Card": "liabilities.travel",
        }

    def test_an_account_nothing_matches_is_set_to_be_created(
        self, admin_client: TestClient, migrated_engine: Any
    ) -> None:
        preview = ok(_qif(admin_client, {}))
        assert _account(preview, "Example Card")["existing_account"] is None
        suggested = preview["suggested_request"]
        assert suggested["account_map"] == {
            "Example Checking": {
                "create": {
                    "name": "Example Checking",
                    "type": "checking",
                    "path": "assets.example_checking",
                }
            },
            "Example Card": {
                "create": {
                    "name": "Example Card",
                    "type": "credit_card",
                    "path": "liabilities.example_card",
                }
            },
        }
        # The preview of that request plans the accounts it creates...
        planned = ok(_qif(admin_client, {**_request(suggested), "category_map": {"???": None}}))
        assert _account(planned, "Example Card")["will_create"] == {
            "name": "Example Card",
            "type": "credit_card",
            "path": "liabilities.example_card",
        }
        # Two rows; the payment is the checking side's transfer.
        assert _account(planned, "Example Card")["counts"]["would_import"] == 2
        assert _account(planned, "Example Card")["counts"]["transfers"] == 1
        # ...nothing is created before the commit...
        paths = {a["path"] for a in admin_client.get("/accounts").json()}
        assert "liabilities.example_card" not in paths
        # ...the commit creates them, and the same request again creates nothing.
        request = {**_request(suggested), "category_map": {"???": None}}
        first = ok(_qif(admin_client, request, preview=False))
        assert sorted(first["accounts_created"]) == [
            "assets.example_checking",
            "liabilities.example_card",
        ]
        assert (first["imported"], first["transfers_created"]) == (5, 1)
        again = ok(_qif(admin_client, request, preview=False))
        assert again["accounts_created"] == []
        assert again["imported"] == 0
        assert balances(admin_client)["liabilities.example_card"] == Decimal("182.00")

    def test_null_leaves_a_qif_account_out(self, admin_client: TestClient) -> None:
        _create(admin_client, "Example Checking", "checking", "assets.example_checking")
        request = {
            "account_map": {"Example Checking": "assets.example_checking", "Example Card": None},
            "category_map": {"???": None},
        }
        preview = ok(_qif(admin_client, request))
        assert _account(preview, "Example Card")["counts"]["skipped_unmapped"] == 3
        stats = ok(_qif(admin_client, request, preview=False))
        # Three rows, and the payment as a one-sided row (counted apart).
        assert stats["imported"] == 3
        assert stats["one_leg_transfers"] == 1

    def test_a_feed_cutoff_and_a_suspect_sign_are_in_the_request(
        self, admin_client: TestClient
    ) -> None:
        _create(admin_client, "Example Checking", "checking", "assets.example_checking")
        preview = ok(_qif(admin_client, {}))
        options = preview["suggested_request"]["account_options"]
        # No feed and plausible signs: nothing to say per account.
        assert options == {}


class TestCsvAccounts:
    def test_a_file_without_account_names_is_left_for_the_person(
        self, admin_client: TestClient
    ) -> None:
        preview = ok(_csv(admin_client, {}))
        assert _account(preview, "__default__")["existing_account"] is None
        assert preview["suggested_request"]["account_map"] == {}

    def test_create_works_for_a_csv_file_too(self, admin_client: TestClient) -> None:
        request = {
            "account_map": {
                "__default__": {
                    "create": {
                        "name": "Example Wallet",
                        "type": "cash",
                        "path": "assets.example_wallet",
                    }
                }
            }
        }
        preview = ok(_csv(admin_client, request))
        assert _account(preview, "__default__")["will_create"]["path"] == "assets.example_wallet"
        stats = ok(_csv(admin_client, request, preview=False))
        assert stats["accounts_created"] == ["assets.example_wallet"]
        assert stats["imported"] == 3
        assert ok(_csv(admin_client, request, preview=False))["imported"] == 0

    def test_a_create_without_a_name_or_with_an_unknown_type_is_refused(
        self, admin_client: TestClient
    ) -> None:
        # The file names no account: a create needs a name; and a type Purser knows.
        for create in ({}, {"type": "cash"}, {"name": "Wallet", "type": "boat"}):
            for preview in (True, False):
                resp = _csv(
                    admin_client,
                    {"account_map": {"__default__": {"create": create}}},
                    preview=preview,
                )
                assert resp.status_code == 422, (create, resp.text)


# ---------------------------------------------------------------------------
# Categories: one shape for every file type, the same-name match, "No category"
# ---------------------------------------------------------------------------


class TestCategoryDetails:
    def test_qif_and_csv_previews_list_each_category(self, admin_client: TestClient) -> None:
        _create(admin_client, "Example Checking", "checking", "assets.example_checking")
        preview = ok(
            _qif(admin_client, {"account_map": {"Example Checking": "assets.example_checking"}})
        )
        fuel = _category(preview, "Auto:Fuel")
        assert (fuel["entries"], fuel["total"], fuel["mapped"], fuel["error"]) == (
            2,
            "-18.0000",
            False,
            None,
        )
        assert fuel["resolves_to"] == [
            {"path": "expenses.auto.fuel", "entries": 2, "total": "-18.0000", "exists": False}
        ]
        assert _category(preview, "???")["error"] is not None
        assert _category(preview, "???")["resolves_to"] == []
        assert _category(preview, "Salary")["resolves_to"][0]["path"] == "income.salary"

        csv = ok(_csv(admin_client, {}))
        assert [c["name"] for c in csv["category_details"]] == ["Coffee", "Groceries", "Salary"]
        assert _category(csv, "Groceries")["total"] == "-25.0000"

    def test_a_category_of_the_same_name_is_suggested(self, admin_client: TestClient) -> None:
        _create(admin_client, "Transportation", "category_expense", "expenses.transportation")
        _create(admin_client, "Fuel", "category_expense", "expenses.transportation.fuel")
        preview = ok(_qif(admin_client, {}))
        fuel = _category(preview, "Auto:Fuel")
        assert fuel["existing_category"] == {
            "path": "expenses.transportation.fuel",
            "name": "Fuel",
        }
        assert preview["suggested_request"]["category_map"] == {
            "Auto:Fuel": "expenses.transportation.fuel"
        }
        # Mapped as suggested, it lands there and nothing new is made for it.
        mapped = ok(_qif(admin_client, _request(preview["suggested_request"])))
        assert (
            _category(mapped, "Auto:Fuel")["resolves_to"][0]["path"]
            == "expenses.transportation.fuel"
        )
        assert _category(mapped, "Auto:Fuel")["existing_category"] is None
        assert "expenses.auto.fuel" not in mapped["categories_created"]

    def test_no_suggestion_when_two_have_the_name_or_the_root_differs(
        self, admin_client: TestClient
    ) -> None:
        _create(admin_client, "Car", "category_expense", "expenses.car")
        _create(admin_client, "Fuel", "category_expense", "expenses.car.fuel")
        _create(admin_client, "Boat", "category_expense", "expenses.boat")
        _create(admin_client, "Fuel", "category_expense", "expenses.boat.fuel")
        _create(admin_client, "Groceries", "category_income", "income.groceries")
        preview = ok(_qif(admin_client, {}))
        assert _category(preview, "Auto:Fuel")["existing_category"] is None
        assert _category(preview, "Food:Groceries")["existing_category"] is None
        assert preview["suggested_request"]["category_map"] == {}

    def test_no_suggestion_when_its_own_path_exists(self, admin_client: TestClient) -> None:
        _create(admin_client, "Salary", "category_income", "income.salary")
        _create(admin_client, "Work", "category_income", "income.work")
        _create(admin_client, "Salary", "category_income", "income.work.salary")
        preview = ok(_qif(admin_client, {}))
        assert _category(preview, "Salary")["existing_category"] is None


class TestNoCategory:
    def test_null_sends_each_line_to_the_placeholder_of_its_sign(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        _create(admin_client, "Example Checking", "checking", "assets.example_checking")
        request = {
            "account_map": {"Example Checking": "assets.example_checking", "Example Card": None},
            "category_map": {"???": None, "Salary": None},
        }
        preview = ok(_qif(admin_client, request))
        assert preview["categories_unresolved"] == []
        assert preview["category_paths"]["???"] == "expenses.uncategorized"
        assert preview["category_paths"]["Salary"] == "income.uncategorized"
        assert _category(preview, "???")["mapped"] is True
        assert _category(preview, "???")["resolves_to"][0]["path"] == "expenses.uncategorized"
        stats = ok(_qif(admin_client, request, preview=False))
        # The two lines, and the payment to the card left out (one-sided).
        assert stats["uncategorized"] == 3
        assert stats["categories_created"] == preview["categories_created"]
        booked = " ".join(row[3] for row in ledger(migrated_engine))
        assert "income.uncategorized=-1500.0000" in booked
        assert "expenses.uncategorized=15.0000" in booked

    def test_null_and_balance_only_for_one_name_is_refused(self, admin_client: TestClient) -> None:
        resp = _csv(
            admin_client,
            {"category_map": {"Coffee": None}, "balance_only_categories": ["Coffee"]},
        )
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Quicken: the request to start from, the same as --write-request
# ---------------------------------------------------------------------------


class TestQuickenSuggestedRequest:
    @pytest.fixture
    def file(self, tmp_path: Path) -> Path:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account("Example Checking")
        old = store.add_account("Example Old Card", "CREDITCARD", closed_on=date(2021, 3, 1))
        auto = store.add_category("Auto")
        fuel = store.add_category("Fuel", parent=auto)
        store.row(checking, date(2020, 1, 2), "900.00", payee="Synthetic Employer", status=CLEARED)
        store.row(checking, date(2020, 1, 9), "-31.00", payee="Synthetic Pump", category=fuel)
        store.row(
            checking,
            today() - timedelta(days=200),
            "-12.00",
            payee="Synthetic Check",
            status=UNCLEARED,
        )
        store.row(old, date(2020, 5, 1), "-15.00", payee="Synthetic Diner")
        store.row(old, date(2020, 6, 1), "15.00", payee="Synthetic Refund")
        return store.close()

    def test_it_closes_closed_accounts_and_posts_old_uncleared_rows(
        self, admin_client: TestClient, file: Path, migrated_engine: Engine
    ) -> None:
        _create(admin_client, "Transportation", "category_expense", "expenses.transportation")
        _create(admin_client, "Fuel", "category_expense", "expenses.transportation.fuel")
        preview = ok(post(admin_client, file, {"investments": {}}, preview=True))
        suggested = preview["suggested_request"]
        assert suggested["close_closed"] is True
        assert suggested["uncleared_older_than"] == {
            "days": None,
            "before": (today() - timedelta(days=90)).isoformat(),
            "action": "post",
        }
        assert suggested["category_map"] == {"Auto:Fuel": "expenses.transportation.fuel"}
        assert suggested["account_map"]["Example Old Card"] == {
            "create": {
                "name": "Example Old Card",
                "type": "credit_card",
                "path": "liabilities.example_old_card",
            }
        }
        stats = ok(post(admin_client, file, _request(suggested)))
        assert stats["old_uncleared_posted"] == 1
        assert [c["file_account"] for c in stats["closed"]] == ["Example Old Card"]
        booked = " ".join(row[3] for row in ledger(migrated_engine))
        assert "expenses.transportation.fuel=31.0000" in booked
        assert "expenses.auto" not in booked

    def test_a_given_request_keeps_what_it_says(self, admin_client: TestClient, file: Path) -> None:
        given = {
            "account_map": {"Example Old Card": None},
            "category_map": {"Auto:Fuel": None},
            "uncleared_older_than": None,
        }
        suggested = ok(post(admin_client, file, given, preview=True))["suggested_request"]
        assert suggested["account_map"]["Example Old Card"] is None
        assert suggested["category_map"] == {"Auto:Fuel": None}
        assert suggested["uncleared_older_than"] is None

    def test_write_request_writes_the_same_request(
        self, admin_client: TestClient, file: Path, tmp_path: Path
    ) -> None:
        from purser.cli import app

        request_file = tmp_path / "request.json"
        result = CliRunner().invoke(
            app, ["import-quicken", str(file), "--write-request", str(request_file)]
        )
        assert result.exit_code == 0, result.output
        written = json.loads(request_file.read_text())
        preview = ok(post(admin_client, file, {"investments": {}}, preview=True))
        assert written == preview["suggested_request"]

    def test_null_in_the_category_map_of_a_quicken_file(
        self, admin_client: TestClient, file: Path, migrated_engine: Engine
    ) -> None:
        request = {
            "account_map": {"Example Checking": {"create": {}}, "Example Old Card": None},
            "category_map": {"Auto:Fuel": None},
        }
        preview = ok(post(admin_client, file, request, preview=True))
        fuel = next(c for c in preview["category_details"] if c["name"] == "Auto:Fuel")
        assert fuel["resolves_to"][0]["path"] == "expenses.uncategorized"
        stats = ok(post(admin_client, file, request))
        # The fuel line, and the paycheck the file left without a category.
        assert stats["uncategorized"] == 2
        booked = " ".join(row[3] for row in ledger(migrated_engine))
        assert "expenses.uncategorized=31.0000" in booked


# ---------------------------------------------------------------------------
# Guardrail 3: the same request twice adds nothing, whatever the targets say
# ---------------------------------------------------------------------------


_TARGETS = st.fixed_dictionaries(
    {
        name: st.sampled_from(["existing", "create", "create", "null"])
        for name in ("Checking", "Savings", "Card")
    }
)


class TestTargetsTwiceProperty:
    @settings(max_examples=40, deadline=None)
    @given(file=_files(), spell=_spelled, targets=_TARGETS, no_category=st.booleans())
    def test_the_same_request_twice_adds_nothing(
        self,
        migrated_engine: Engine,
        file: tuple[list[Any], list[dict[str, Any]]],
        spell: list[int],
        targets: dict[str, str],
        no_category: bool,
    ) -> None:
        """A request that maps each file account to an existing account,
        creates it or leaves it out, and sends a category to "No category":
        the commit again adds no row, no account and moves no balance."""
        from purser import import_mapping
        from purser import ledger as ls
        from purser.db import get_sessionmaker

        rows, _entries = file
        content = _render(rows, spell[: len(rows)])
        account_map: dict[str, import_mapping.Target] = {
            name: (
                path
                if targets[name] == "existing"
                else import_mapping.CreateAccount(path=f"{path}_new")
                if targets[name] == "create"
                else None
            )
            for name, _type, path in _PROPERTY_ACCOUNTS
            # Only the names the file uses: a register, or a transfer's other side.
            if name in {row[0] for row in rows} | {row[4][1:-1] for row in rows}
        }
        reset_db(migrated_engine)
        with get_sessionmaker()() as s:
            for name, type_, path in _PROPERTY_ACCOUNTS:
                ls.create_account(s, name=name, type_=type_, path=path, actor_token_id=None)
            s.commit()

            def run() -> None:
                import_mapping.import_file(
                    s,
                    content,
                    fmt="qif",
                    date_format="mdy",
                    account_map=account_map,
                    account_options={},
                    category_overrides=[],
                    category_map={"Transfers": None} if no_category else {},
                    balance_only_categories=None,
                    token=None,
                )
                s.commit()

            run()
            count, held = _rows(migrated_engine), _balances(migrated_engine)
            accounts = _account_count(migrated_engine)
            run()
            assert _rows(migrated_engine) == count
            assert _balances(migrated_engine) == held
            assert _account_count(migrated_engine) == accounts


def _account_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar_one())


class TestSuggestedCutoff:
    def test_a_quicken_account_a_feed_covers_gets_the_previews_cutoff(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """Matched to an account a feed covers, the starting request gives
        it the cutoff the preview suggests for that account (the first row
        Purser holds), so the file never books rows beside the feed's."""
        from tests.test_qif import _seed_feed_flat

        _create(admin_client, "Example Checking", "checking", "assets.example_checking")
        _seed_feed_flat(
            account_path="assets.example_checking",
            when=date(2024, 4, 15),
            tag="s204",
            amount="-9.00",
        )
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account("Example Checking")
        store.row(checking, date(2024, 4, 1), "-250.00", payee="Synthetic Rent")
        store.row(checking, date(2024, 4, 15), "-9.00", payee="Synthetic Coffee")
        path = store.close()

        suggested = ok(post(admin_client, path, {}, preview=True))["suggested_request"]
        assert suggested["account_map"]["Example Checking"] == "assets.example_checking"
        assert suggested["account_options"]["Example Checking"]["cutoff"] == "2024-04-15"
        # The same date the preview of that request suggests.
        mapped = ok(post(admin_client, path, _request(suggested), preview=True))
        account = next(a for a in mapped["accounts"] if a["name"] == "Example Checking")
        assert account["default_cutoff"] == "2024-04-15"
        assert account["counts"]["skipped_cutoff"] == 1


class TestNoCategoryCreatesNothing:
    def test_the_placeholder_is_never_a_created_category_in_preview_or_commit(
        self, admin_client: TestClient
    ) -> None:
        """Sent to "No category", lines land on the placeholder of their sign;
        neither the preview nor the commit lists it among the categories
        created, whichever row first needs it."""
        request = {
            "account_map": {"__default__": {"create": {"name": "Example Wallet", "type": "cash"}}},
            "category_map": {"Coffee": None, "Salary": None},
        }
        preview = ok(_csv(admin_client, request))
        assert not {"expenses.uncategorized", "income.uncategorized"} & set(
            preview["categories_created"]
        )
        stats = ok(_csv(admin_client, request, preview=False))
        assert (
            stats["categories_created"]
            == preview["categories_created"]
            == [
                "expenses",
                "expenses.groceries",
            ]
        )
        assert stats["uncategorized"] == 2


# ---------------------------------------------------------------------------
# Review of #1106: a suggested request always previews and commits, and the
# commit does only what the preview showed
# ---------------------------------------------------------------------------

ONE_ACCOUNT_QIF = """!Account
NExample Checking
TBank
^
!Type:Bank
D02/01/2024
T-50.00
PSynthetic Move
L[Example Elsewhere]
^
D02/03/2024
T-9.00
PSynthetic Cafe
LDining
^
"""


class TestReviewFixes:
    def test_a_create_for_a_name_the_file_does_not_have_is_refused(
        self, admin_client: TestClient
    ) -> None:
        request = {
            "account_map": {
                "Example Checking": {"create": {}},
                "Example Card": None,
                "Example Typo": {"create": {"type": "savings"}},
            },
            "category_map": {"???": None},
        }
        for preview in (True, False):
            resp = _qif(admin_client, request, preview=preview)
            assert resp.status_code == 422, resp.text
            assert "Example Typo" in resp.text
        paths = {a["path"] for a in admin_client.get("/accounts").json()}
        assert "assets.example_typo" not in paths

    def test_a_closed_purser_account_with_rows_to_write_is_left_for_the_person(
        self, admin_client: TestClient
    ) -> None:
        account_id = _create(admin_client, "Example Card", "credit_card", "liabilities.old_card")
        closed = admin_client.post(f"/accounts/{account_id}/close", json={})
        assert closed.status_code == 200, closed.text
        preview = ok(_qif(admin_client, {}))
        card = _account(preview, "Example Card")["existing_account"]
        assert card["closed"] is True and "is closed and takes no new rows" in card["review"]
        suggested = preview["suggested_request"]
        # Not mapped, not created: the person decides.
        assert "Example Card" not in suggested["account_map"]
        assert ok(_qif(admin_client, _request(suggested)))

    def test_a_re_import_into_a_closed_account_maps_to_it_and_creates_nothing(
        self, admin_client: TestClient
    ) -> None:
        content = (
            "!Account\nNExample Wallet\nTCash\n^\n!Type:Cash\n"
            "D01/02/2024\nT10.00\nPSynthetic Refund\nLGifts\n^\n"
            "D01/03/2024\nT-10.00\nPSynthetic Shop\nLGifts\n^\n"
        )
        first_body = {"content": content, "account_map": {"Example Wallet": {"create": {}}}}
        first = ok(admin_client.post("/import/qif", json=first_body))
        assert first["accounts_created"] == ["assets.example_wallet"]
        wallet = next(
            a for a in admin_client.get("/accounts").json() if a["path"] == "assets.example_wallet"
        )
        closed = admin_client.post(f"/accounts/{wallet['id']}/close", json={})
        assert closed.status_code == 200, closed.text
        preview = ok(admin_client.post("/import/qif/preview", json={"content": content}))
        existing = _account(preview, "Example Wallet")["existing_account"]
        assert existing["closed"] is True and existing["review"] is None
        suggested = preview["suggested_request"]
        assert suggested["account_map"]["Example Wallet"] == "assets.example_wallet"
        again = ok(
            admin_client.post("/import/qif", json={"content": content, **_request(suggested)})
        )
        assert (again["imported"], again["accounts_created"]) == (0, [])

    def test_the_preview_refuses_what_the_commit_refuses_for_a_closed_account(
        self, admin_client: TestClient
    ) -> None:
        account_id = _create(admin_client, "Old Card", "credit_card", "liabilities.old_card")
        assert admin_client.post(f"/accounts/{account_id}/close", json={}).status_code == 200
        _create(admin_client, "Example Checking", "checking", "assets.example_checking")
        request = {
            "account_map": {
                "Example Checking": "assets.example_checking",
                "Example Card": "liabilities.old_card",
            },
            "category_map": {"???": None},
        }
        preview = _qif(admin_client, request)
        commit = _qif(admin_client, request, preview=False)
        assert preview.status_code == commit.status_code == 422, (preview.text, commit.text)
        assert "liabilities.old_card is closed" in preview.text

    def test_an_account_named_only_in_a_transfer_is_listed_and_suggested(
        self, admin_client: TestClient
    ) -> None:
        preview = ok(admin_client.post("/import/qif/preview", json={"content": ONE_ACCOUNT_QIF}))
        elsewhere = _account(preview, "Example Elsewhere")
        assert elsewhere["transfers_only"] is True
        assert elsewhere["transactions"] == 0
        suggested = preview["suggested_request"]
        # Nothing of that name: left out, so the transfer books one-sided.
        assert suggested["account_map"]["Example Elsewhere"] is None
        body = {"content": ONE_ACCOUNT_QIF, **_request(suggested)}
        assert ok(admin_client.post("/import/qif/preview", json=body))
        stats = ok(admin_client.post("/import/qif", json=body))
        assert stats["one_leg_transfers"] == 1

    def test_an_account_named_only_in_a_transfer_maps_to_the_account_of_its_name(
        self, admin_client: TestClient
    ) -> None:
        _create(admin_client, "Example Elsewhere", "savings", "assets.elsewhere")
        preview = ok(admin_client.post("/import/qif/preview", json={"content": ONE_ACCOUNT_QIF}))
        suggested = preview["suggested_request"]
        assert suggested["account_map"]["Example Elsewhere"] == "assets.elsewhere"
        body = {"content": ONE_ACCOUNT_QIF, **_request(suggested)}
        stats = ok(admin_client.post("/import/qif", json=body))
        assert stats["transfers_created"] == 1
        assert balances(admin_client)["assets.elsewhere"] == Decimal("50.00")

    def test_the_suggested_request_keeps_the_balance_only_names_and_no_payee(
        self, admin_client: TestClient
    ) -> None:
        overrides = [
            {"payee": {"mode": "contains", "text": "synthetic cafe"}, "category": "expenses.coffee"}
        ]
        preview = ok(
            _csv(
                admin_client,
                {"category_overrides": overrides, "balance_only_categories": ["Coffee"]},
            )
        )
        suggested = preview["suggested_request"]
        assert suggested["balance_only_categories"] == ["Coffee"]
        # Never the overrides: they name payees, which a preview never echoes.
        assert "category_overrides" not in suggested
        assert "synthetic cafe" not in str(preview).casefold()

    def test_a_root_category_is_never_the_same_name(self, admin_client: TestClient) -> None:
        # An earlier import made the roots `income` and `expenses`.
        ok(_csv(admin_client, {"account_map": {"__default__": None}}))
        ok(
            _csv(
                admin_client,
                {"account_map": {"__default__": {"create": {"name": "W", "type": "cash"}}}},
                preview=False,
            )
        )
        content = "Date,Payee,Amount,Category\n2024-03-01,Synthetic Tenant,900.00,Rental:Income\n"
        preview = ok(admin_client.post("/import/csv/preview", json={"content": content}))
        rental = _category(preview, "Rental:Income")
        assert rental["existing_category"] is None

    def test_two_accounts_with_one_path_leave_the_second_for_the_person(
        self, admin_client: TestClient
    ) -> None:
        content = (
            "Date,Payee,Amount,Account\n"
            "2024-03-01,Synthetic Shop,-5.00,Joint Checking\n"
            "2024-03-02,Synthetic Shop,-6.00,Joint-Checking\n"
        )
        preview = ok(admin_client.post("/import/csv/preview", json={"content": content}))
        suggested = preview["suggested_request"]["account_map"]
        assert suggested["Joint Checking"]["create"]["path"] == "assets.joint_checking"
        assert suggested["Joint-Checking"] is None
        body = {"content": content, **_request(preview["suggested_request"])}
        assert ok(admin_client.post("/import/csv/preview", json=body))

    def test_the_quicken_suggested_request_echoes_no_payee(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account("Example Checking")
        store.row(checking, date(2020, 1, 2), "-9.00", payee="Synthetic Cafe")
        path = store.close()
        request = {
            "category_overrides": [
                {
                    "payee": {"mode": "contains", "text": "synthetic cafe"},
                    "category": "expenses.coffee",
                    "note": "a private note",
                }
            ]
        }
        resp = post(admin_client, path, request, preview=True)
        assert resp.status_code == 200, resp.text
        assert "synthetic cafe" not in resp.text.casefold()
        assert "a private note" not in resp.text
        assert resp.json()["suggested_request"]["category_overrides"] is None

    def test_the_quicken_preview_keeps_the_requests_close_closed(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        card = store.add_account("Example Old Card", "CREDITCARD", closed_on=date(2021, 3, 1))
        store.row(card, date(2020, 5, 1), "-15.00", payee="Synthetic Diner")
        path = store.close()
        suggested = ok(post(admin_client, path, {"close_closed": False}, preview=True))[
            "suggested_request"
        ]
        assert suggested["close_closed"] is False

    def test_write_request_leaves_out_investment_accounts_it_cannot_read(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        """A file whose investment tables are of another Quicken version:
        the starting request is written with the investment account left
        out, as before."""
        from purser.cli import app

        store = QuickenStore(tmp_path / "data")
        checking = store.add_account("Example Checking")
        broker = store.add_account("Example Broker", "BROKERAGENORMAL")
        store.row(checking, date(2020, 1, 2), "100.00", payee="Synthetic Employer")
        store.investment(broker, date(2020, 1, 3), "-10.00")
        path = store.close()
        request_file = tmp_path / "request.json"
        result = CliRunner().invoke(
            app, ["import-quicken", str(path), "--write-request", str(request_file)]
        )
        assert result.exit_code == 0, result.output
        written = json.loads(request_file.read_text())
        assert "Example Broker" not in written["account_map"]
        assert written["investments"] is None
        assert ok(post(admin_client, path, written))


# ---------------------------------------------------------------------------
# Old uncleared rows, every format (Mike, 2026-12-04; decision 204 item 3)
# ---------------------------------------------------------------------------


def _uncleared_qif() -> str:
    """One account that marks rows cleared: an old unmarked row (200 days
    ago) and a recent one (10 days ago)."""

    def day(n: int) -> str:
        return (today() - timedelta(days=n)).strftime("%m/%d/%Y")

    return (
        "!Account\nNExample Checking\nTBank\n^\n!Type:Bank\n"
        f"D{day(400)}\nT500.00\nPSynthetic Employer\nLSalary\nC*\n^\n"
        f"D{day(200)}\nT-40.00\nPSynthetic Check 101\nLGifts\n^\n"
        f"D{day(10)}\nT-25.00\nPSynthetic Check 102\nLGifts\n^\n"
    )


class TestUnclearedEveryFormat:
    def test_a_qif_file_with_old_uncleared_rows_suggests_posting_them(
        self, admin_client: TestClient
    ) -> None:
        content = _uncleared_qif()
        preview = ok(admin_client.post("/import/qif/preview", json={"content": content}))
        suggested = preview["suggested_request"]
        assert suggested["uncleared_older_than"] == {
            "days": None,
            "before": (today() - timedelta(days=90)).isoformat(),
            "action": "post",
        }
        body = {"content": content, **_request(suggested)}
        counted = ok(admin_client.post("/import/qif/preview", json=body))
        counts = _account(counted, "Example Checking")["counts"]
        assert (counts["old_uncleared_posted"], counts["uncleared"]) == (1, 1)
        stats = ok(admin_client.post("/import/qif", json=body))
        assert stats["per_account"]["Example Checking"] == counts
        assert stats["old_uncleared_posted"] == 1

    def test_without_the_rule_every_uncleared_row_lands_expected_as_before(
        self, admin_client: TestClient
    ) -> None:
        body = {
            "content": _uncleared_qif(),
            "account_map": {"Example Checking": {"create": {}}},
        }
        stats = ok(admin_client.post("/import/qif", json=body))
        assert (stats["uncleared"], stats["old_uncleared_posted"]) == (2, 0)

    def test_a_file_with_no_cleared_marks_suggests_no_rule(self, admin_client: TestClient) -> None:
        preview = ok(_csv(admin_client, {}))
        assert preview["suggested_request"]["uncleared_older_than"] is None

    def test_a_csv_account_rule_leaves_old_uncleared_rows_out(
        self, admin_client: TestClient
    ) -> None:
        content = (
            "Date,Payee,Amount,Cleared\n"
            f"{(today() - timedelta(days=300)).isoformat()},Synthetic Employer,900.00,c\n"
            f"{(today() - timedelta(days=200)).isoformat()},Synthetic Check,-40.00,\n"
        )
        request = {
            "content": content,
            "account_map": {"__default__": {"create": {"name": "Example Wallet", "type": "cash"}}},
            "account_options": {
                "__default__": {
                    "uncleared": {
                        "before": (today() - timedelta(days=90)).isoformat(),
                        "action": "leave_out",
                    }
                }
            },
        }
        preview = ok(admin_client.post("/import/csv/preview", json=request))
        counts = _account(preview, "__default__")["counts"]
        assert counts["skipped_old_uncleared"] == 1
        stats = ok(admin_client.post("/import/csv", json=request))
        assert stats["per_account"]["__default__"] == counts
        assert (
            preview["suggested_request"]["account_options"]["__default__"]["uncleared"]["action"]
            == "leave_out"
        )

    def test_an_account_rule_for_a_name_the_file_does_not_have_is_refused(
        self, admin_client: TestClient
    ) -> None:
        body = {
            "content": _uncleared_qif(),
            "account_options": {"Example Typo": {"uncleared": {"days": 30, "action": "post"}}},
        }
        resp = admin_client.post("/import/qif/preview", json=body)
        assert resp.status_code == 422, resp.text


class TestRoundTwo:
    def test_a_line_sent_to_a_placeholder_by_path_books_there_whatever_its_sign(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """The reviewer's three lines, all money in: a file category named
        Uncategorized, a category mapped to expenses.uncategorized, an
        override to it. As on main, all three land in expenses.uncategorized,
        where the preview says they go (the file category's total is money
        out, so its root is expenses)."""
        content = (
            "!Account\nNExample Checking\nTBank\n^\n!Type:Bank\n"
            "D01/01/2024\nT-10.00\nPSynthetic Shop\nLUncategorized\n^\n"
            "D01/02/2024\nT4.00\nPSynthetic Shop\nLUncategorized\n^\n"
            "D01/03/2024\nT6.00\nPSynthetic Store\nLRefund\n^\n"
            "D01/04/2024\nT5.00\nPSynthetic Kiosk\nLGifts\n^\n"
        )
        body = {
            "content": content,
            "account_map": {"Example Checking": {"create": {}}},
            "category_map": {"Refund": "expenses.uncategorized"},
            "category_overrides": [
                {
                    "payee": {"mode": "contains", "text": "synthetic kiosk"},
                    "category": "expenses.uncategorized",
                }
            ],
        }
        preview = ok(admin_client.post("/import/qif/preview", json=body))
        assert preview["category_paths"]["Uncategorized"] == "expenses.uncategorized"
        assert preview["category_paths"]["Refund"] == "expenses.uncategorized"
        ok(admin_client.post("/import/qif", json=body))
        booked = " ".join(row[3] for row in ledger(migrated_engine))
        for amount in ("-4.0000", "-6.0000", "-5.0000"):
            assert f"expenses.uncategorized={amount}" in booked
        assert "income.uncategorized" not in booked

    def test_a_quicken_account_with_rows_for_a_closed_purser_account_is_not_suggested(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        account_id = _create(admin_client, "Example Old Card", "credit_card", "liabilities.visa")
        assert admin_client.post(f"/accounts/{account_id}/close", json={}).status_code == 200
        store = QuickenStore(tmp_path / "data")
        card = store.add_account("Example Old Card", "CREDITCARD", closed_on=date(2021, 3, 1))
        bad = store.add_category("???")
        store.row(card, date(2020, 5, 1), "-15.00", payee="Synthetic Diner")
        store.row(card, date(2020, 6, 1), "-3.00", payee="Synthetic Stand", category=bad)
        path = store.close()
        preview = ok(post(admin_client, path, {}, preview=True))
        existing = next(a for a in preview["accounts"] if a["name"] == "Example Old Card")[
            "existing_account"
        ]
        assert "is closed and takes no new rows" in existing["review"]
        suggested = preview["suggested_request"]
        assert "Example Old Card" not in suggested["account_map"]
        notes = " ".join(suggested["review"])
        assert "Example Old Card: liabilities.visa is closed" in notes
        assert 'category "???"' in notes
        assert ok(post(admin_client, path, _request(suggested), preview=True))


CARD_QIF = (
    "!Account\nNExample Card\nTCCard\n^\n!Type:CCard\n"
    "D01/02/2024\nT10.00\nPSynthetic Shop\nLGifts\n^\n"
    "D01/03/2024\nT10.00\nPSynthetic Shop\nLGifts\n^\n"
    "D01/09/2024\nT-20.00\nPSynthetic Payment\nLGifts\n^\n"
)


class TestRoundThree:
    """A closed match is judged on the plan the suggested request runs: the
    suggestion gives an account matched to a closed Purser account no
    `invert` and no cutoff (#1106 review, round 3)."""

    def _import_and_close(self, admin_client: TestClient, invert: bool) -> None:
        body = {
            "content": CARD_QIF,
            "account_map": {"Example Card": {"create": {}}},
            "account_options": {"Example Card": {"invert": invert}},
        }
        ok(admin_client.post("/import/qif", json=body))
        card = next(
            a
            for a in admin_client.get("/accounts").json()
            if a["path"] == "liabilities.example_card"
        )
        closed = admin_client.post(f"/accounts/{card['id']}/close", json={})
        assert closed.status_code == 200, closed.text

    def test_a_card_imported_without_invert_and_closed_is_mapped_without_invert(
        self, admin_client: TestClient
    ) -> None:
        self._import_and_close(admin_client, invert=False)
        preview = ok(admin_client.post("/import/qif/preview", json={"content": CARD_QIF}))
        suggested = preview["suggested_request"]
        assert suggested["account_map"]["Example Card"] == "liabilities.example_card"
        assert "Example Card" not in suggested["account_options"]
        body = {"content": CARD_QIF, **_request(suggested)}
        assert ok(admin_client.post("/import/qif/preview", json=body))
        stats = ok(admin_client.post("/import/qif", json=body))
        assert (stats["imported"], stats["accounts_created"]) == (0, [])

    def test_a_card_imported_with_invert_and_closed_is_left_for_the_person(
        self, admin_client: TestClient
    ) -> None:
        self._import_and_close(admin_client, invert=True)
        preview = ok(admin_client.post("/import/qif/preview", json={"content": CARD_QIF}))
        card = _account(preview, "Example Card")["existing_account"]
        assert "is closed and takes no new rows" in card["review"]
        assert "Example Card" not in preview["suggested_request"]["account_map"]
        # Mapped with invert by the person, as first imported: nothing to write.
        body = {
            "content": CARD_QIF,
            "account_map": {"Example Card": "liabilities.example_card"},
            "account_options": {"Example Card": {"invert": True}},
        }
        assert ok(admin_client.post("/import/qif/preview", json=body))
        assert ok(admin_client.post("/import/qif", json=body))["imported"] == 0

    def test_an_old_unmarked_opening_balance_alone_suggests_no_rule(
        self, admin_client: TestClient
    ) -> None:
        def day(n: int) -> str:
            return (today() - timedelta(days=n)).strftime("%m/%d/%Y")

        content = (
            "!Account\nNExample Checking\nTBank\n^\n!Type:Bank\n"
            f"D{day(400)}\nT100.00\nPOpening Balance\nL[Example Checking]\n^\n"
            f"D{day(300)}\nT-10.00\nPSynthetic Shop\nLGifts\nC*\n^\n"
        )
        preview = ok(admin_client.post("/import/qif/preview", json={"content": content}))
        assert preview["suggested_request"]["uncleared_older_than"] is None


# ---------------------------------------------------------------------------
# PR #1127 review: what the Import page reads from the API
# ---------------------------------------------------------------------------


class TestPageReads:
    def test_new_transactions_counts_a_transfer_once_in_preview_and_commit(
        self, admin_client: TestClient
    ) -> None:
        """The dataset QIF: two accounts, a payment between them. Review and
        Result show one number, from the same code: the payment is one
        transaction, though both registers carry it."""
        request = {
            "account_map": {"Example Checking": {"create": {}}, "Example Card": {"create": {}}},
            "category_map": {"???": None},
        }
        preview = ok(_qif(admin_client, request))
        stats = ok(_qif(admin_client, request, preview=False))
        # 3 checking rows, 2 card rows and the payment between them.
        assert preview["new_transactions"] == stats["new_transactions"] == 6
        assert ok(_qif(admin_client, request, preview=False))["new_transactions"] == 0

    def test_a_qif_account_says_where_a_new_account_would_go(
        self, admin_client: TestClient
    ) -> None:
        preview = ok(_qif(admin_client, {}))
        assert _account(preview, "Example Card")["suggested_path"] == "liabilities.example_card"
        csv = ok(_csv(admin_client, {}))
        assert _account(csv, "__default__")["suggested_path"] is None

    def test_a_members_default_quicken_import_leaves_investment_accounts_out(
        self,
        admin_client: TestClient,
        history: Any,  # noqa: F811 - the fixture
    ) -> None:
        """Decision 204 (7): a member's suggested request leaves the
        investment accounts out with a note, so its default import goes
        through; an admin's maps them."""
        member = _headers(admin_client, ["read", "write"])
        admin_suggested = ok(post(admin_client, history.path, {"investments": {}}, preview=True))[
            "suggested_request"
        ]
        assert admin_suggested["account_map"]["Brokerage One"] is not None
        resp = post(admin_client, history.path, {"investments": {}}, preview=True, headers=member)
        suggested = ok(resp)["suggested_request"]
        assert suggested["account_map"]["Brokerage One"] is None
        assert suggested["investments"] is not None
        assert any("Only an admin can import" in note for note in suggested["review"])
        stats = post(admin_client, history.path, _request(suggested), headers=member)
        assert stats.status_code == 200, stats.text

    def test_a_signed_in_apps_quicken_import_is_a_members(
        self,
        admin_client: TestClient,
        history: Any,  # noqa: F811 - the fixture
    ) -> None:
        """Decision 378: an admin's app is no administrator here. Its preview
        leaves the investment accounts out as a member's does, and committing
        an admin's mapping of them is 403 browser_sign_in_required."""
        from tests.test_oauth_grants import _signed_in

        native = {"Authorization": f"Bearer {_signed_in(admin_client)['access_token']}"}
        admin_suggested = ok(post(admin_client, history.path, {"investments": {}}, preview=True))[
            "suggested_request"
        ]
        resp = post(admin_client, history.path, {"investments": {}}, preview=True, headers=native)
        assert ok(resp)["suggested_request"]["account_map"]["Brokerage One"] is None
        refused = post(admin_client, history.path, _request(admin_suggested), headers=native)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "browser_sign_in_required"
        assert "brokerage_one" in refused.json()["detail"]["message"]

    def test_a_member_maps_an_investment_account_to_an_existing_brokerage_account(
        self,
        admin_client: TestClient,
        history: Any,  # noqa: F811 - the fixture
        migrated_engine: Engine,
    ) -> None:
        """A member may map an investment account to an existing brokerage
        account (the server needs no admin for it): its holdings and cash are
        imported, and Review's figure is what lands (#1127 review)."""
        # Holdings tracked in Purser already: an import switches nothing.
        brokerage = _create(
            admin_client, "Example Brokerage", "brokerage", "assets.example_brokerage"
        )
        resp = admin_client.patch(f"/accounts/{brokerage}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
        member = _headers(admin_client, ["read", "write"])
        first = post(admin_client, history.path, {"investments": {}}, preview=True, headers=member)
        request = _request(ok(first)["suggested_request"])
        request["account_map"]["Brokerage One"] = "assets.example_brokerage"
        preview = ok(post(admin_client, history.path, request, preview=True, headers=member))
        assert preview["investments"]["requires_admin"] is False
        with migrated_engine.connect() as conn:
            before = conn.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        stats = ok(post(admin_client, history.path, request, headers=member))
        with migrated_engine.connect() as conn:
            after = conn.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        assert stats["investments"]["quantities_recorded"] > 0
        assert stats["investments"]["cash_rows_recorded"] > 0
        assert preview["new_transactions"] == stats["new_transactions"] == after - before


class TestCountsWhatLands:
    def test_a_quicken_files_count_includes_the_investment_cash_rows(
        self,
        admin_client: TestClient,
        history: Any,  # noqa: F811 - the fixture
        migrated_engine: Engine,
    ) -> None:
        """Review's figure is every transaction the request adds, whichever
        half writes it: the preview's new_transactions is the change in the
        ledger's transactions, and the result says the same (#1127 review)."""
        first = ok(post(admin_client, history.path, {"investments": {}}, preview=True))
        request = _request(first["suggested_request"])
        request["investments"] = {
            **request["investments"],
            "security_map": {"EXAMPLE PLAN FUND": "EXPLAN"},
        }
        preview = ok(post(admin_client, history.path, request, preview=True))
        cash = sum(
            a["plan"]["cash"]["rows_to_record"]
            for a in preview["investments"]["accounts"]
            if a["plan"]
        )
        assert cash > 0
        with migrated_engine.connect() as conn:
            before = conn.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        stats = ok(post(admin_client, history.path, request))
        with migrated_engine.connect() as conn:
            after = conn.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        assert preview["new_transactions"] == stats["new_transactions"] == after - before

    def test_the_count_holds_after_an_earlier_import_of_one_investment_account(
        self,
        admin_client: TestClient,
        history: Any,  # noqa: F811 - the fixture
        migrated_engine: Engine,
    ) -> None:
        """Brokerage One imported first into an existing brokerage account
        (a member's choice); the admin's import of the whole file then counts
        what lands (#1127 review, round 3 browser walk)."""
        brokerage = _create(
            admin_client, "Example Brokerage", "brokerage", "assets.example_brokerage"
        )
        resp = admin_client.patch(f"/accounts/{brokerage}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
        member = _headers(admin_client, ["read", "write"])
        first = post(admin_client, history.path, {"investments": {}}, preview=True, headers=member)
        request = _request(ok(first)["suggested_request"])
        request["account_map"]["Brokerage One"] = "assets.example_brokerage"
        ok(post(admin_client, history.path, request, headers=member))

        first = ok(post(admin_client, history.path, {"investments": {}}, preview=True))
        request = _request(first["suggested_request"])
        request["investments"] = {
            **request["investments"],
            "security_map": {"EXAMPLE PLAN FUND": "EXPLAN"},
        }
        preview = ok(post(admin_client, history.path, request, preview=True))
        with migrated_engine.connect() as conn:
            before = conn.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        stats = ok(post(admin_client, history.path, request))
        with migrated_engine.connect() as conn:
            after = conn.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        assert preview["new_transactions"] == stats["new_transactions"] == after - before
