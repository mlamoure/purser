"""The Quicken data-file import request, round two (issues #850, #852, #853,
#854, #855, #856, #857, #859, #860) and three (#893, #895): per-account
rules for old uncleared rows, a starting request that maps to accounts the
ledger has (never a closed account to an open one by name alone), the cutoff
numbers, why an override matched nothing, unlinked transfer lines sent to an
account (paired with the other register's side a few days away), a category
for one-leg rows into accounts left out, closing on a past day, running the
same request twice, and opening balances that are not income. Every name,
date and amount is invented."""

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from tests.conftest import today
from tests.quicken_store import CLEARED, RECONCILED, UNCLEARED, Line, QuickenStore
from tests.test_quicken_import import (
    balances,
    ledger,
    nothing_created,
    ok,
    post,
    transaction_count,
)

CHECKING = "Example Checking"
LOAN = "Example Loan"
CARD = "Example Card"
BROKER = "Example Brokerage"
SAVINGS = "Example Savings"


def _counts(preview: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {a["name"]: a["counts"] for a in preview["accounts"]}


def _account(preview: dict[str, Any], name: str) -> dict[str, Any]:
    return next(a for a in preview["accounts"] if a["name"] == name)


def _expected_payees(client: TestClient) -> list[str]:
    page = client.get("/transactions", params={"status": "expected"}).json()
    return sorted(t["payee"] for t in page["items"])


# ---------------------------------------------------------------------------
# #850: old uncleared rows, per account, before a date or the cutoff
# ---------------------------------------------------------------------------


class TestUnclearedPerAccount:
    """A checking account whose two uncleared rows must wait (its bank never
    showed them yet) and a loan whose uncleared interest rows must post: one
    request-wide threshold cannot tell them apart; a rule per account can."""

    @pytest.fixture
    def file(self, tmp_path: Path) -> Path:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        loan = store.add_account(LOAN, "LOAN")
        store.row(checking, date(2020, 1, 2), "900.00", payee="Synthetic Employer", status=CLEARED)
        store.row(checking, date(2020, 2, 3), "-25.00", payee="Synthetic Check A", status=UNCLEARED)
        store.row(checking, date(2020, 4, 3), "-35.00", payee="Synthetic Check B", status=UNCLEARED)
        store.row(loan, date(2019, 12, 1), "-5000.00", payee="Synthetic Lender", status=RECONCILED)
        store.row(loan, date(2020, 2, 1), "-20.00", payee="Synthetic Interest", status=UNCLEARED)
        store.row(loan, date(2020, 3, 1), "-21.00", payee="Synthetic Interest", status=UNCLEARED)
        store.row(loan, date(2020, 4, 1), "-22.00", payee="Synthetic Interest", status=UNCLEARED)
        return store.close()

    MAP: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        CHECKING: {"create": {}},
        LOAN: {"create": {}},
    }

    def test_an_account_rule_before_its_cutoff_posts_only_that_account(
        self, admin_client: TestClient, file: Path
    ) -> None:
        request = {
            "account_map": self.MAP,
            "account_options": {
                LOAN: {"cutoff": "2020-05-01", "uncleared": {"before": "cutoff", "action": "post"}}
            },
        }
        preview = ok(post(admin_client, file, request, preview=True))
        counts = _counts(preview)
        assert counts[LOAN]["old_uncleared_posted"] == 3
        assert counts[CHECKING]["old_uncleared_posted"] == 0
        assert counts[CHECKING]["uncleared"] == 2
        stats = ok(post(admin_client, file, request))
        assert stats["per_account"] == counts
        assert _expected_payees(admin_client) == ["Synthetic Check A", "Synthetic Check B"]
        assert balances(admin_client)["liabilities.example_loan"] == Decimal("-5063.00")

    def test_a_date_posts_the_rows_before_it_and_an_account_can_opt_out(
        self, admin_client: TestClient, file: Path
    ) -> None:
        request = {
            "account_map": self.MAP,
            # Request-wide: everything before 15 March posts...
            "uncleared_older_than": {"before": "2020-03-15", "action": "post"},
            # ...except on checking, whose rows wait for the bank.
            "account_options": {CHECKING: {"uncleared": {"action": "expected"}}},
        }
        stats = ok(post(admin_client, file, request))
        assert stats["per_account"][LOAN]["old_uncleared_posted"] == 2
        assert stats["per_account"][CHECKING]["old_uncleared_posted"] == 0
        assert _expected_payees(admin_client) == [
            "Synthetic Check A",
            "Synthetic Check B",
            "Synthetic Interest",
        ]

    def test_a_transfer_posts_when_either_sides_rule_posts_it(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        loan = store.add_account(LOAN, "LOAN")
        store.row(checking, date(2020, 1, 2), "900.00", payee="Synthetic Employer", status=CLEARED)
        store.row(loan, date(2019, 12, 1), "-500.00", payee="Synthetic Lender", status=RECONCILED)
        store.transfer(
            checking, loan, date(2020, 2, 1), "100.00", payee="Synthetic Payment", status=UNCLEARED
        )
        path = store.close()
        request = {
            "account_map": self.MAP,
            "account_options": {LOAN: {"uncleared": {"before": "2021-01-01", "action": "post"}}},
        }
        stats = ok(post(admin_client, path, request))
        assert stats["transfers_created"] == 1
        assert stats["per_account"][LOAN]["old_uncleared_posted"] == 1
        assert stats["per_account"][CHECKING]["old_uncleared_posted"] == 1
        assert _expected_payees(admin_client) == []

    def test_bad_rules_are_refused(self, admin_client: TestClient, file: Path) -> None:
        for extra in (
            {"uncleared_older_than": {"days": 30, "before": "2020-01-01", "action": "post"}},
            {"uncleared_older_than": {"action": "post"}},
            {"uncleared_older_than": {"before": "soon", "action": "post"}},
            {"account_options": {"Nobody": {"uncleared": {"days": 1, "action": "post"}}}},
            {"account_options": {LOAN: {"uncleared": {"days": 1, "action": "expected"}}}},
        ):
            for preview in (True, False):
                resp = post(admin_client, file, {"account_map": self.MAP, **extra}, preview=preview)
                assert resp.status_code == 422, (extra, resp.text)

    def test_the_starting_request_posts_the_uncleared_rows_of_a_closed_account(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        from purser.cli import app

        store = QuickenStore(tmp_path / "data")
        loan = store.add_account(LOAN, "LOAN", closed_on=date(2020, 6, 30))
        store.row(loan, date(2019, 12, 1), "-60.00", payee="Synthetic Lender", status=RECONCILED)
        store.row(loan, date(2020, 2, 1), "-20.00", payee="Synthetic Interest", status=UNCLEARED)
        store.row(loan, date(2020, 6, 1), "80.00", payee="Synthetic Payoff", status=UNCLEARED)
        path = store.close()
        request_file = tmp_path / "request.json"
        result = CliRunner().invoke(
            app, ["import-quicken", str(path), "--write-request", str(request_file)]
        )
        assert result.exit_code == 0, result.output
        request = json.loads(request_file.read_text())
        assert request["account_options"][LOAN]["uncleared"] == {
            "days": None,
            "before": "2020-07-01",
            "action": "post",
        }
        request["close_closed"] = True
        stats = ok(post(admin_client, path, request))
        assert stats["old_uncleared_posted"] == 2
        assert [c["file_account"] for c in stats["closed"]] == [LOAN]


# ---------------------------------------------------------------------------
# #852 and #859: a starting request that maps; the same request twice
# ---------------------------------------------------------------------------


class TestAccountsThatExist:
    @pytest.fixture
    def file(self, tmp_path: Path) -> Path:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        card = store.add_account(CARD, "CREDITCARD")
        savings = store.add_account(SAVINGS, "SAVINGS")
        store.row(checking, date(2024, 1, 2), "100.00", payee="Synthetic Employer")
        store.row(card, date(2024, 1, 3), "-10.00", payee="Synthetic Grocer")
        store.row(savings, date(2024, 1, 4), "5.00", payee="Synthetic Interest")
        return store.close()

    def test_the_starting_request_maps_to_an_account_at_the_path_or_of_the_name(
        self, admin_client: TestClient, file: Path
    ) -> None:

        # At the suggested path, and one of the same name elsewhere.
        for body in (
            {"name": "Checking", "type": "checking", "path": "assets.example_checking"},
            {"name": "example card", "type": "credit_card", "path": "liabilities.visa"},
        ):
            assert admin_client.post("/accounts", json=body).status_code == 201
        preview = ok(post(admin_client, file, {}, preview=True))
        assert _account(preview, CHECKING)["existing_account"]["match"] == "path"
        assert _account(preview, CARD)["existing_account"] == {
            "id": _account(preview, CARD)["existing_account"]["id"],
            "path": "liabilities.visa",
            "match": "name",
            "closed": False,
            "review": None,
        }
        assert _account(preview, SAVINGS)["existing_account"] is None
        request = preview["suggested_request"]
        assert request["account_map"] == {
            CHECKING: "assets.example_checking",
            CARD: "liabilities.visa",
            SAVINGS: {
                "create": {
                    "name": SAVINGS,
                    "type": "savings",
                    "path": "assets.example_savings",
                }
            },
        }
        assert request["review"] == []
        # The request is valid as written.
        stats = ok(post(admin_client, file, request))
        assert stats["accounts_created"] == ["assets.example_savings"]

    def test_the_same_request_with_create_entries_runs_twice(
        self, admin_client: TestClient, file: Path, migrated_engine: Engine
    ) -> None:
        request = {"account_map": {CHECKING: {"create": {}}, CARD: {"create": {}}, SAVINGS: None}}
        first = ok(post(admin_client, file, request))
        assert sorted(first["accounts_created"]) == [
            "assets.example_checking",
            "liabilities.example_card",
        ]
        before = ledger(migrated_engine)
        preview = ok(post(admin_client, file, request, preview=True))
        assert _account(preview, CHECKING)["found_created"] == "assets.example_checking"
        assert _account(preview, CHECKING)["will_create"] is None
        second = ok(post(admin_client, file, request))
        assert nothing_created(second)
        assert second["accounts_created"] == []
        assert second["accounts_found"] == ["assets.example_checking", "liabilities.example_card"]
        assert ledger(migrated_engine) == before

    def test_an_account_made_by_hand_at_the_path_is_still_refused(
        self, admin_client: TestClient, file: Path
    ) -> None:
        body = {"name": "Mine", "type": "checking", "path": "assets.example_checking"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        request = {"account_map": {CHECKING: {"create": {}}, CARD: None, SAVINGS: None}}
        resp = post(admin_client, file, request)
        assert resp.status_code == 422
        assert "an account is already there" in resp.json()["detail"]

    def test_an_account_another_file_account_created_is_refused(
        self, admin_client: TestClient, file: Path
    ) -> None:
        ok(
            post(
                admin_client,
                file,
                {"account_map": {CHECKING: {"create": {}}, CARD: None, SAVINGS: None}},
            )
        )
        request = {
            "account_map": {
                CHECKING: "assets.example_checking",
                CARD: None,
                SAVINGS: {"create": {"type": "checking", "path": "assets.example_checking"}},
            }
        }
        resp = post(admin_client, file, request)
        assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# #853: the cutoff numbers
# ---------------------------------------------------------------------------


class TestCutoffCheck:
    def test_the_first_feed_row_is_the_suggestion_and_the_preview_says_what_each_leaves_out(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        from tests.test_qif import _seed_feed_flat

        body = {"name": CHECKING, "type": "checking", "path": "assets.example_checking"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        first_feed = date(2024, 4, 15)
        _seed_feed_flat(
            account_path="assets.example_checking", when=first_feed, tag="c853", amount="-9.00"
        )
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        store.row(checking, date(2024, 4, 1), "-250.00", payee="Synthetic Rent")
        store.row(checking, date(2024, 4, 13), "-20.00", payee="Synthetic Grocer")
        store.row(checking, date(2024, 4, 14), "-30.00", payee="Synthetic Fuel")
        store.row(checking, date(2024, 4, 15), "-9.00", payee="Synthetic Coffee")
        path = store.close()

        preview = ok(
            post(
                admin_client,
                path,
                {"account_map": {CHECKING: "assets.example_checking"}},
                preview=True,
            )
        )
        account = _account(preview, CHECKING)
        assert account["default_cutoff"] == "2024-04-15"
        check = account["cutoff_check"]
        assert check["first_feed_date"] == "2024-04-15"
        assert check["file_balance"] == "-300.0000"
        assert check["ledger_balance"] == "0.0000"
        by_cutoff = {c["cutoff"]: c for c in check["choices"]}
        assert by_cutoff["2024-04-15"]["suggested"] is True
        assert by_cutoff["2024-04-15"]["left_out"] == {"rows": 0, "total": "0.0000"}
        assert by_cutoff["2024-04-12"]["left_out"] == {"rows": 2, "total": "-50.0000"}
        assert by_cutoff["2024-04-12"]["file_balance"] == "-250.0000"

        # The Import page keeps the file's uncleared rule when changing targets
        # (#1748). Even with options supplied, the mapped row gives the feed date.
        remapped = ok(
            post(
                admin_client,
                path,
                {
                    "account_map": {CHECKING: "assets.example_checking"},
                    "account_options": {CHECKING: {"uncleared": {"action": "post", "days": 90}}},
                },
                preview=True,
            )
        )
        assert _account(remapped, CHECKING)["default_cutoff"] == "2024-04-15"

        # A cutoff the request gives after the feed's start books rows twice.
        later = ok(
            post(
                admin_client,
                path,
                {
                    "account_map": {CHECKING: "assets.example_checking"},
                    "account_options": {CHECKING: {"cutoff": "2024-04-16"}},
                },
                preview=True,
            )
        )
        mine = next(
            c for c in _account(later, CHECKING)["cutoff_check"]["choices"] if c["requested"]
        )
        assert mine["overlap"] == {"rows": 1, "total": "-9.0000"}

    def test_qif_keeps_its_margin(self) -> None:
        from purser import qif_import

        assert qif_import.cutoff_margin("qif") == timedelta(days=3)
        assert qif_import.cutoff_margin("quicken") == timedelta(0)


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in (
        ("Checking", "checking", "assets.checking"),
        ("Card", "credit_card", "liabilities.card"),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# #854: why an override matched nothing
# ---------------------------------------------------------------------------

PAYEES_QIF = """!Account
NChecking
TBank
^
!Type:Bank
D1/5/2024
T-40.00
PEXAMPLE AIR 0000000000000
LTravel
^
D1/6/2024
T-12.00
PSynthetic Grocer
LFood
^
"""


class TestUnmatchedOverrides:
    def test_the_preview_tells_a_word_boundary_from_a_typo_and_from_a_condition(
        self, seeded: None, admin_client: TestClient
    ) -> None:
        overrides = [
            {"payee": {"mode": "prefix", "text": "EXAMPLE AIR 0"}, "category": "expenses.travel"},
            {"payee": {"mode": "contains", "text": "exmaple"}, "category": "expenses.travel"},
            {
                "payee": {"mode": "contains", "text": "synthetic grocer"},
                "direction": "credit",
                "category": "expenses.food",
            },
            {"payee": {"mode": "prefix", "text": "EXAMPLE AIR"}, "category": "expenses.travel"},
        ]
        body = {
            "content": PAYEES_QIF,
            "account_map": {"Checking": "assets.checking"},
            "category_overrides": overrides,
        }
        preview = ok(admin_client.post("/import/qif/preview", json=body))
        assert preview["category_overrides_unmatched"] == [0, 1, 2]
        detail = {d["index"]: d for d in preview["category_overrides_unmatched_detail"]}
        assert (detail[0]["payees_starting_with"], detail[0]["payees_matching_text"]) == (1, 0)
        assert "word boundary" in detail[0]["hint"]
        assert detail[1]["payees_containing"] == 0 and "spelling" in detail[1]["hint"]
        assert detail[2]["payees_matching_text"] == 1 and "direction" in detail[2]["hint"]
        # No payee text in the answer.
        assert "0000000000000" not in json.dumps(preview["category_overrides_unmatched_detail"])
        result = ok(admin_client.post("/import/qif", json=body))
        assert result["category_overrides_unmatched_detail"] == list(detail.values())


# ---------------------------------------------------------------------------
# #855: unlinked transfer lines sent to an account
# ---------------------------------------------------------------------------


class TestUnlinkedTransfersToAnAccount:
    @staticmethod
    def build(
        path: Path, *, card_side: bool = False, split: bool = False, card_day: int = 10
    ) -> Path:
        store = QuickenStore(path)
        checking = store.add_account(CHECKING)
        card = store.add_account(CARD, "CREDITCARD")
        food = store.add_category("Food", kind="expense")
        store.row(checking, date(2024, 1, 2), "1000.00", payee="Synthetic Employer")
        store.row(card, date(2024, 1, 3), "-100.00", payee="Synthetic Grocer", category=food)
        if split:
            store.row(
                checking,
                date(2024, 1, 10),
                "-130.00",
                payee="Synthetic Card Payment",
                lines=[Line("-100.00", store.transfer_tag), Line("-30.00", food)],
            )
        else:
            store.row(
                checking,
                date(2024, 1, 10),
                "-100.00",
                payee="Synthetic Card Payment",
                category=store.transfer_tag,
            )
        if card_side:
            store.row(
                card,
                date(2024, 1, card_day),
                "100.00",
                payee="Synthetic Card Payment",
                category=store.transfer_tag,
            )
        return store.close()

    MAP: dict[str, Any] = {  # noqa: RUF012 - read-only test data
        CHECKING: {"create": {}},
        CARD: {"create": {}},
    }

    @staticmethod
    def to(account: str, **extra: Any) -> dict[str, Any]:
        return {
            "payee": {"mode": "contains", "text": "card payment"},
            "file_categories": ["Transfer"],
            "category": f"[{account}]",
            **extra,
        }

    def test_a_row_becomes_a_transfer_to_the_account(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.build(tmp_path / "data")
        request = {"account_map": self.MAP, "category_overrides": [self.to(CARD)]}
        preview = ok(post(admin_client, path, request, preview=True))
        (entry,) = preview["category_overrides"]
        assert (entry["category"], entry["rows"], entry["amount"]) == (
            "[Example Card]",
            1,
            "-100.00",
        )
        assert entry["from_categories"] == [
            {"file_category": "Transfer", "lines": 1, "amount": "-100.00"}
        ]
        stats = ok(post(admin_client, path, request))
        assert stats["transfers_created"] == 1
        assert stats["category_overrides"] == preview["category_overrides"]
        assert balances(admin_client) == {
            "assets.example_checking": Decimal("900.00"),
            "liabilities.example_card": Decimal("0.00"),
        }
        before = ledger(migrated_engine)
        again = ok(
            post(
                admin_client,
                path,
                {
                    **request,
                    "account_map": {
                        CHECKING: "assets.example_checking",
                        CARD: "liabilities.example_card",
                    },
                },
            )
        )
        assert nothing_created(again)
        assert ledger(migrated_engine) == before

    def test_a_row_an_earlier_import_booked_under_a_category_becomes_the_transfer_once(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """The row is in the ledger under a category from a run without the
        override. Sending it to the card now completes the transfer from it
        (#849): the transfer is booked and the row absorbed into it, so the
        money moves once; a further run writes nothing."""
        path = self.build(tmp_path / "data")
        ok(post(admin_client, path, {"account_map": self.MAP}))
        assert balances(admin_client)["liabilities.example_card"] == Decimal("-100.00")
        mapped = {CHECKING: "assets.example_checking", CARD: "liabilities.example_card"}
        request = {"account_map": mapped, "category_overrides": [self.to(CARD)]}
        preview = ok(post(admin_client, path, request, preview=True))
        stats = ok(post(admin_client, path, request))
        assert stats["per_account"] == _counts(preview)
        assert (stats["transfers_created"], stats["completed_transfers"]) == (1, 1)
        assert stats["imported"] == 0
        assert stats["category_overrides"][0]["already_imported"] == 1
        assert balances(admin_client) == {
            "assets.example_checking": Decimal("900.00"),
            "liabilities.example_card": Decimal("0.00"),
        }
        before = ledger(migrated_engine)
        again = ok(post(admin_client, path, request))
        assert nothing_created(again) and again["completed_transfers"] == 0
        assert again["transfers_auto_linked"] == 0 and again["transfers_absorbed"] == 0
        assert ledger(migrated_engine) == before

    def test_a_one_leg_row_into_an_account_left_out_completes_when_it_is_mapped(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """Sent to a card left out, the line lands as a one-leg row in the
        card's left_out_category. A later run that creates the card completes
        the transfer from that row (#849), once: the third run of the same
        request finds the card it created (#859) and writes nothing."""
        path = self.build(tmp_path / "data")
        first = ok(
            post(
                admin_client,
                path,
                {
                    "account_map": {CHECKING: {"create": {}}, CARD: None},
                    "category_overrides": [self.to(CARD)],
                    "account_options": {CARD: {"left_out_category": "expenses.card_payments"}},
                },
            )
        )
        assert first["one_leg_transfers"] == 1
        request = {"account_map": self.MAP, "category_overrides": [self.to(CARD)]}
        second = ok(post(admin_client, path, request))
        assert (second["transfers_created"], second["completed_transfers"]) == (1, 1)
        assert second["transfers_absorbed"] == 0  # absorbed by the import, not the pass
        assert balances(admin_client) == {
            "assets.example_checking": Decimal("900.00"),
            "liabilities.example_card": Decimal("0.00"),
        }
        before = ledger(migrated_engine)
        third = ok(post(admin_client, path, request))
        assert nothing_created(third) and third["completed_transfers"] == 0
        assert third["accounts_found"] == ["assets.example_checking", "liabilities.example_card"]
        assert ledger(migrated_engine) == before

    def test_both_sides_sent_to_each_other_are_one_transfer(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self.build(tmp_path / "data", card_side=True)
        request = {
            "account_map": self.MAP,
            "category_overrides": [
                self.to(CARD, file_account=CHECKING),
                self.to(CHECKING, file_account=CARD),
            ],
        }
        stats = ok(post(admin_client, path, request))
        assert stats["transfers_created"] == 1
        assert balances(admin_client) == {
            "assets.example_checking": Decimal("900.00"),
            "liabilities.example_card": Decimal("0.00"),
        }

    def test_both_sides_dated_apart_pair_from_the_data_file_too(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        """#893: the card shows the payment two days before checking does.
        The data file rides the same planner as QIF and CSV: one transfer,
        on the earlier date, and the preview says the lines paired."""
        path = self.build(tmp_path / "data", card_side=True, card_day=8)
        request = {
            "account_map": self.MAP,
            "category_overrides": [
                self.to(CARD, file_account=CHECKING),
                self.to(CHECKING, file_account=CARD),
            ],
        }
        preview = ok(post(admin_client, path, request, preview=True))
        for entry in preview["category_overrides"]:
            assert (entry["paired_lines"], entry["most_days_apart"]) == (1, 2)
            assert entry["unpaired_lines"] == 0
        stats = ok(post(admin_client, path, request))
        assert stats["transfers_created"] == 1
        assert stats["per_account"] == _counts(preview)
        assert balances(admin_client) == {
            "assets.example_checking": Decimal("900.00"),
            "liabilities.example_card": Decimal("0.00"),
        }
        before = ledger(migrated_engine)
        mapped = {CHECKING: "assets.example_checking", CARD: "liabilities.example_card"}
        again = ok(post(admin_client, path, {**request, "account_map": mapped}))
        assert nothing_created(again)
        assert ledger(migrated_engine) == before

    def test_a_split_line_becomes_a_transfer_and_the_rest_keeps_its_category(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.build(tmp_path / "data", split=True)
        request = {"account_map": self.MAP, "category_overrides": [self.to(CARD)]}
        stats = ok(post(admin_client, path, request))
        assert (stats["transfers_created"], stats["split_transfers"]) == (1, 1)
        assert balances(admin_client) == {
            "assets.example_checking": Decimal("870.00"),
            "liabilities.example_card": Decimal("0.00"),
        }
        before = ledger(migrated_engine)
        mapped = {CHECKING: "assets.example_checking", CARD: "liabilities.example_card"}
        again = ok(
            post(admin_client, path, {"account_map": mapped, "category_overrides": [self.to(CARD)]})
        )
        assert nothing_created(again)
        assert ledger(migrated_engine) == before

    def test_into_an_account_left_out_it_lands_as_a_one_leg_row(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path = self.build(tmp_path / "data")
        request = {
            "account_map": {CHECKING: {"create": {}}, CARD: None},
            "category_overrides": [self.to(CARD)],
            "account_options": {CARD: {"left_out_category": "expenses.card_payments"}},
        }
        stats = ok(post(admin_client, path, request))
        assert stats["one_leg_transfers"] == 1
        page = admin_client.get("/transactions", params={"account": "assets.example_checking"})
        rows = {r["amount"]: r for r in page.json()["items"]}
        assert rows["-100.0000"]["category_path"] == "expenses.card_payments"

    def test_a_target_the_file_does_not_have_is_refused(
        self, admin_client: TestClient, tmp_path: Path, migrated_engine: Engine
    ) -> None:
        path = self.build(tmp_path / "data")
        for target in ("Nobody", ""):
            request = {"account_map": self.MAP, "category_overrides": [self.to(target)]}
            for preview in (True, False):
                assert post(admin_client, path, request, preview=preview).status_code == 422
        assert transaction_count(migrated_engine) == 0


# ---------------------------------------------------------------------------
# #895: a closed account is not mapped to an open one by name alone
# ---------------------------------------------------------------------------


class TestClosedAndOpenAccountsOfOneName:
    """The file has an old card, closed years ago, and today's card under
    another name; Purser's current card carries the old card's name."""

    OLD = "Example Card"
    NEW = "Example Card x1234"

    @pytest.fixture
    def file(self, tmp_path: Path) -> Path:
        store = QuickenStore(tmp_path / "data")
        old = store.add_account(self.OLD, "CREDITCARD", closed_on=date(2019, 6, 30))
        new = store.add_account(self.NEW, "CREDITCARD")
        store.row(old, date(2018, 3, 3), "-40.00", payee="Synthetic Grocer", status=RECONCILED)
        store.row(old, date(2019, 6, 1), "40.00", payee="Synthetic Payment", status=RECONCILED)
        store.row(new, date(2024, 2, 3), "-25.00", payee="Synthetic Grocer", status=CLEARED)
        return store.close()

    def test_a_name_match_is_flagged_and_not_written_into_the_request(
        self, admin_client: TestClient, file: Path, tmp_path: Path
    ) -> None:
        from purser.cli import app

        body = {"name": self.OLD, "type": "credit_card", "path": "liabilities.visa"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        preview = ok(post(admin_client, file, {}, preview=True))
        existing = _account(preview, self.OLD)["existing_account"]
        assert (existing["path"], existing["match"], existing["closed"]) == (
            "liabilities.visa",
            "name",
            False,
        )
        assert "closed in the file" in existing["review"]
        assert "liabilities.visa" in existing["review"]
        assert _account(preview, self.NEW)["existing_account"] is None

        request_file = tmp_path / "request.json"
        result = CliRunner().invoke(
            app, ["import-quicken", str(file), "--write-request", str(request_file)]
        )
        assert result.exit_code == 0, result.output
        assert f"review: {self.OLD}: closed in the file" in result.output
        request = json.loads(request_file.read_text())
        assert request["account_map"] == {
            self.OLD: {
                "create": {
                    "name": self.OLD,
                    "type": "credit_card",
                    "path": "liabilities.example_card",
                }
            },
            self.NEW: {
                "create": {
                    "name": self.NEW,
                    "type": "credit_card",
                    "path": "liabilities.example_card_x1234",
                }
            },
        }
        (note,) = request["review"]
        assert note.startswith(f"{self.OLD}: closed in the file")
        assert 'map it to "liabilities.visa" instead' in note
        # Valid as written: the live card is left alone.
        stats = ok(post(admin_client, file, request))
        assert sorted(stats["accounts_created"]) == [
            "liabilities.example_card",
            "liabilities.example_card_x1234",
        ]
        assert balances(admin_client)["liabilities.visa"] == Decimal("0.00")

    def test_at_the_suggested_path_it_is_left_out_for_the_person(
        self, admin_client: TestClient, file: Path
    ) -> None:

        body = {"name": "Card", "type": "credit_card", "path": "liabilities.example_card"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        preview = ok(post(admin_client, file, {}, preview=True))
        existing = _account(preview, self.OLD)["existing_account"]
        assert existing["match"] == "path" and "found by its suggested path" in existing["review"]
        request = preview["suggested_request"]
        assert request["account_map"][self.OLD] is None
        assert "Written left out (null)" in request["review"][0]
        assert ok(post(admin_client, file, request, preview=True))

    def test_an_open_file_account_and_a_closed_purser_account_are_flagged_too(
        self, admin_client: TestClient, file: Path
    ) -> None:
        """Rows to write to a closed Purser account (#1106 review): flagged,
        not mapped and not created; the person decides."""
        body = {"name": self.NEW, "type": "credit_card", "path": "liabilities.old_x1234"}
        created = admin_client.post("/accounts", json=body)
        assert created.status_code == 201, created.text
        closed = admin_client.post(f"/accounts/{created.json()['id']}/close", json={})
        assert closed.status_code == 200, closed.text
        preview = ok(post(admin_client, file, {}, preview=True))
        existing = _account(preview, self.NEW)["existing_account"]
        assert existing["closed"] and "is closed and takes no new rows" in existing["review"]
        request = preview["suggested_request"]
        assert self.NEW not in request["account_map"]
        assert any(
            note.startswith(f"{self.NEW}: liabilities.old_x1234") for note in request["review"]
        )

    def test_a_closed_account_matching_a_closed_account_maps_only_for_a_re_import(
        self, admin_client: TestClient, file: Path
    ) -> None:
        """A closed file account and a closed Purser account of one name:
        with rows to write, the person decides (the ledger takes no row on a
        closed account); once the account holds them all (a re-import), the
        match maps and the commit writes nothing (#1106 review)."""
        body = {"name": self.OLD, "type": "credit_card", "path": "liabilities.visa"}
        created = admin_client.post("/accounts", json=body)
        assert created.status_code == 201, created.text
        closed = admin_client.post(f"/accounts/{created.json()['id']}/close", json={})
        assert closed.status_code == 200, closed.text
        preview = ok(post(admin_client, file, {}, preview=True))
        assert "is closed" in _account(preview, self.OLD)["existing_account"]["review"]
        assert self.OLD not in preview["suggested_request"]["account_map"]

        # Reopen, import its rows, close it again: now a re-import.
        reopened = admin_client.post(f"/accounts/{created.json()['id']}/reopen", json={})
        assert reopened.status_code == 200, reopened.text
        first = {"account_map": {self.OLD: "liabilities.visa", self.NEW: None}}
        ok(post(admin_client, file, first))
        closed = admin_client.post(f"/accounts/{created.json()['id']}/close", json={})
        assert closed.status_code == 200, closed.text
        preview = ok(post(admin_client, file, {}, preview=True))
        assert _account(preview, self.OLD)["existing_account"]["review"] is None
        request = preview["suggested_request"]
        assert request["account_map"][self.OLD] == "liabilities.visa"
        stats = ok(
            post(
                admin_client,
                file,
                {**request, "account_map": {**request["account_map"], self.NEW: None}},
            )
        )
        assert stats["imported"] == 0 and stats["accounts_created"] == []


# ---------------------------------------------------------------------------
# #856: one-leg rows into an account left out take its category
# ---------------------------------------------------------------------------


class TestLeftOutCategory:
    @pytest.fixture
    def file(self, tmp_path: Path) -> Path:
        store = QuickenStore(tmp_path / "data")
        checking = store.add_account(CHECKING)
        broker = store.add_account(BROKER, "BROKERAGE")
        store.row(checking, date(2024, 1, 2), "1000.00", payee="Synthetic Employer")
        store.transfer(checking, broker, date(2024, 2, 1), "250.00", payee="Synthetic Contribution")
        store.transfer(checking, broker, date(2024, 3, 1), "250.00", payee="Synthetic Contribution")
        store.investment(broker, date(2024, 2, 2))
        return store.close()

    def test_one_leg_rows_take_the_left_out_accounts_category(
        self, admin_client: TestClient, file: Path, migrated_engine: Engine
    ) -> None:
        request = {
            "account_map": {CHECKING: {"create": {}}},
            "account_options": {BROKER: {"left_out_category": "expenses.investing.contributions"}},
        }
        stats = ok(post(admin_client, file, request))
        assert stats["one_leg_transfers"] == 2
        assert "expenses.investing.contributions" in stats["categories_created"]
        page = admin_client.get(
            "/transactions", params={"category": "expenses.investing.contributions"}
        ).json()
        assert sorted(r["amount"] for r in page["items"]) == ["-250.0000", "-250.0000"]
        before = ledger(migrated_engine)
        mapped = {**request, "account_map": {CHECKING: "assets.example_checking"}}
        assert nothing_created(ok(post(admin_client, file, mapped)))
        assert ledger(migrated_engine) == before

    def test_without_it_they_stay_uncategorized_and_identities_do_not_move(
        self, admin_client: TestClient, file: Path, migrated_engine: Engine
    ) -> None:
        ok(post(admin_client, file, {"account_map": {CHECKING: {"create": {}}}}))
        hashes = {row[0] for row in ledger(migrated_engine)}
        mapped = {
            "account_map": {CHECKING: "assets.example_checking"},
            "account_options": {BROKER: {"left_out_category": "expenses.investing.contributions"}},
        }
        assert nothing_created(ok(post(admin_client, file, mapped)))
        assert {row[0] for row in ledger(migrated_engine)} == hashes

    def test_a_category_that_cannot_be_is_refused(
        self, admin_client: TestClient, file: Path
    ) -> None:
        body = {"name": "Other", "type": "checking", "path": "assets.other"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        for bad in ("assets.other", "[Example Checking]", "equity.opening_balances", "misc.x"):
            request = {
                "account_map": {CHECKING: {"create": {}}},
                "account_options": {BROKER: {"left_out_category": bad}},
            }
            for preview in (True, False):
                resp = post(admin_client, file, request, preview=preview)
                assert resp.status_code == 422, (bad, resp.text)


# ---------------------------------------------------------------------------
# #860: opening balances are not income
# ---------------------------------------------------------------------------


def _income(client: TestClient, year: int) -> Decimal:
    resp = client.get(
        "/categories/income/rollup",
        params={"start": f"{year}-01-01", "end": f"{year}-12-31"},
    )
    assert resp.status_code == 200, resp.text
    # A category leg carries the opposite sign of the account's: income is
    # negative there.
    return -Decimal(resp.json()["total"])


class TestOpeningBalances:
    @pytest.fixture
    def file(self, tmp_path: Path) -> Path:
        store = QuickenStore(tmp_path / "data")
        savings = store.add_account(SAVINGS, "SAVINGS")
        store.opening(savings, date(2023, 1, 1), "5000.00")
        store.row(savings, date(2023, 6, 30), "12.00", payee="Synthetic Interest")
        return store.close()

    def test_an_imported_opening_balance_is_equity_not_income(
        self, admin_client: TestClient, file: Path
    ) -> None:
        stats = ok(post(admin_client, file, {"account_map": {SAVINGS: {"create": {}}}}))
        assert stats["opening_balances"] == 1
        assert balances(admin_client)["assets.example_savings"] == Decimal("5012.00")
        assert _income(admin_client, 2023) == Decimal("12.00")
        page = admin_client.get("/transactions", params={"account": "assets.example_savings"})
        opening = next(r for r in page.json()["items"] if r["amount"] == "5000.0000")
        assert opening["category_path"] == "equity.opening_balances"
        assert opening["opening_balance"] is True and opening["starting_balance"] is True
        # Purser's own entry: an edit is refused, naming what to do.
        resp = admin_client.patch(
            f"/transactions/{opening['id']}", json={"category": "income.interest"}
        )
        assert resp.status_code == 422
        assert "opening balance a file import recorded" in resp.text

    def test_qif_opening_balances_go_there_too(self, admin_client: TestClient) -> None:
        body = {"name": "Savings", "type": "savings", "path": "assets.savings"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        qif = (
            "!Account\nNSavings\nTBank\n^\n!Type:Bank\n"
            "D1/1/2023\nT700.00\nPOpening Balance\nL[Savings]\n^\n"
        )
        stats = ok(
            admin_client.post(
                "/import/qif", json={"content": qif, "account_map": {"Savings": "assets.savings"}}
            )
        )
        assert stats["opening_balances"] == 1
        assert _income(admin_client, 2023) == Decimal("0")

    def test_a_starting_balance_gives_way_to_an_imported_opening_balance(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """The starting balance stands for everything before the horizon; an
        imported opening balance is part of that history, so it gives way by
        it like by any older row and no balance from the horizon on moves."""
        from purser import crypto, starting_balance
        from purser import ledger as ledger_service
        from purser.db import get_sessionmaker
        from purser.feed import drift
        from purser.models import AccountStartingBalance, Connection, RawFetch

        body = {"name": "Savings", "type": "savings", "path": "assets.savings"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        horizon = today() - timedelta(days=30)
        with get_sessionmaker()() as session:
            account = ledger_service.account_by_path(session, "assets.savings")
            # The facts a starting balance from the bank keeps (decision 123):
            # the bank reported 5,100.00 and the account held nothing yet.
            connection = Connection(status="active")
            session.add(connection)
            session.flush()
            fetch = RawFetch(
                connection_id=connection.id,
                content_hash="rf-860-starting-balance",
                payload_enc=crypto.encrypt("{}"),
            )
            session.add(fetch)
            session.flush()
            row = AccountStartingBalance(
                account_id=account.id,
                transaction_id=None,
                raw_fetch_id=fetch.id,
                balance_date=horizon,
                reported=Decimal("5100.00"),
                posted_before=Decimal(0),
                pending_before=Decimal(0),
                basis=drift.PENDING_INCLUSIVE,
                horizon=horizon,
                amount=Decimal(0),
            )
            session.add(row)
            session.flush()
            starting_balance._write(
                session,
                account,
                row,
                amount=Decimal("5100.00"),
                on=horizon - timedelta(days=1),
                actor_token_id=None,
                reason=starting_balance.SET,
            )
            account_id = account.id
            session.commit()
        before = balances(admin_client)["assets.savings"]
        assert before == Decimal("5100.00")
        opened, earned = horizon - timedelta(days=400), horizon - timedelta(days=399)
        qif = (
            "!Account\nNSavings\nTBank\n^\n!Type:Bank\n"
            f"D{opened.month}/{opened.day}/{opened.year}\nT5000.00\nPOpening Balance\n"
            "L[Savings]\n^\n"
            f"D{earned.month}/{earned.day}/{earned.year}\nT40.00\nPSynthetic Interest\n"
            "LInterest\n^\n"
        )
        request = {"content": qif, "account_map": {"Savings": "assets.savings"}}
        ok(admin_client.post("/import/qif", json=request))
        # No balance from the horizon on moves: the entry gave way by both rows.
        assert balances(admin_client)["assets.savings"] == before
        with get_sessionmaker()() as session:
            kept = starting_balance.get(session, account_id)
            assert kept is not None and Decimal(kept.amount) == Decimal("60.00")


class TestMoveOpeningBalances:
    """``purser admin move-opening-balances``: the rows earlier imports left
    on income.opening_balances move to equity.opening_balances through the
    reversal pair, so the income of their year nets to zero, no balance
    changes and the same file imports nothing again."""

    def test_old_rows_move_and_nothing_else_changes(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import ledger as ledger_service
        from purser.cli import app
        from purser.core import ledger as core
        from purser.db import get_sessionmaker

        body = {"name": "Savings", "type": "savings", "path": "assets.savings"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        qif = (
            "!Account\nNSavings\nTBank\n^\n!Type:Bank\n"
            "D1/1/2023\nT700.00\nPOpening Balance\nL[Savings]\n^\n"
        )
        request = {"content": qif, "account_map": {"Savings": "assets.savings"}}
        # What an import made before #860 left: the same row, same identity,
        # on the old category. Made here directly from the plan's hash.
        preview_hash = self._opening_hash()
        with get_sessionmaker()() as session:
            legacy = ledger_service.create_account(
                session,
                name="Opening balances",
                type_="category_income",
                path="income.opening_balances",
                actor_token_id=None,
            )
            account = ledger_service.account_by_path(session, "assets.savings")
            ledger_service.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(legacy.id),
                amount=Decimal("700.00"),
                date=date(2023, 1, 1),
                payee_name="Opening Balance",
                description="Opening balance",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=preview_hash,
            )
            # A row a person booked there by hand is left alone.
            ledger_service.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(legacy.id),
                amount=Decimal("1.00"),
                date=date(2023, 2, 1),
                description="By hand",
                requested_status=core.Status.POSTED,
                origin=core.Origin.HUMAN,
                token=None,
            )
            session.commit()
        assert _income(admin_client, 2023) == Decimal("701.00")
        balance = balances(admin_client)["assets.savings"]

        runner = CliRunner()
        dry = runner.invoke(app, ["admin", "move-opening-balances"])
        assert dry.exit_code == 0, dry.output
        assert "Would move 1" in dry.output and "Dry run" in dry.output
        assert _income(admin_client, 2023) == Decimal("701.00")

        done = runner.invoke(app, ["admin", "move-opening-balances", "--yes"])
        assert done.exit_code == 0, done.output
        assert "Moved 1" in done.output
        assert _income(admin_client, 2023) == Decimal("1.00")
        assert balances(admin_client)["assets.savings"] == balance
        with migrated_engine.connect() as conn:
            audited = conn.execute(
                text(
                    "SELECT count(*) FROM audit_log"
                    " WHERE action = 'transaction.opening_balance_moved'"
                )
            ).scalar_one()
        assert audited == 1
        # The same file again: found by its hash, nothing created.
        assert nothing_created(ok(admin_client.post("/import/qif", json=request)))
        # And a second run has nothing left to move.
        again = runner.invoke(app, ["admin", "move-opening-balances", "--yes"])
        assert again.exit_code == 0 and "Moved 0" in again.output

    @staticmethod
    def _opening_hash() -> str:
        from purser import qif_import

        return qif_import._opening_hash("Savings", date(2023, 1, 1), Decimal("700.00"))


# ---------------------------------------------------------------------------
# With the reconciliation report's own dates and terms (#858, decision 172)
# ---------------------------------------------------------------------------

from tests import test_feed  # noqa: E402 - the feed harness, as test_quicken_import uses it

harness = test_feed.harness
feed_env = test_feed.feed_env


class TestWithTheReport:
    """``cutoff_check`` (#853) and the report's ``day_before_cutoff`` and
    ``day_before_feed`` dates (#858) read one file and one ledger, so they
    agree; an imported opening balance (#860), on equity.opening_balances
    like the starting balance from the bank, is a file row in the report,
    never that starting balance."""

    def _file(self, path: Path, opening: str = "4000.00") -> tuple[Path, date, date]:
        horizon = today() - timedelta(days=20)
        cutoff = horizon - timedelta(days=3)
        store = QuickenStore(path)
        checking = store.add_account(CHECKING)
        store.opening(checking, today() - timedelta(days=400), opening)
        store.row(checking, today() - timedelta(days=100), "100.00", payee="Synthetic Refund")
        store.row(checking, cutoff, "30.00", payee="Synthetic Refund")
        store.row(checking, horizon - timedelta(days=1), "22.34", payee="Synthetic Refund")
        return store.close(), horizon, cutoff

    def test_cutoff_check_agrees_with_the_days_before_the_cutoff_and_the_feed(
        self, harness: test_feed.FeedHarness, tmp_path: Path
    ) -> None:
        from tests import test_starting_balance as starting

        starting._mapped(harness, starting=True)
        path, horizon, cutoff = self._file(tmp_path / "data")
        request = {
            "account_map": {CHECKING: "assets.checking"},
            "account_options": {CHECKING: {"cutoff": cutoff.isoformat()}},
        }
        preview = ok(post(harness.client, path, request, preview=True))
        check = _account(preview, CHECKING)["cutoff_check"]
        (report,) = preview["reconciliation"]
        points = {b["kind"]: b for b in report["balances"]}
        assert check["first_feed_date"] == horizon.isoformat()
        assert points["day_before_feed"]["as_of"] == (horizon - timedelta(days=1)).isoformat()
        assert Decimal(check["file_balance"]) == Decimal(points["day_before_feed"]["file_balance"])
        mine = next(c for c in check["choices"] if c["requested"])
        assert mine["cutoff"] == cutoff.isoformat()
        assert Decimal(mine["file_balance"]) == Decimal(points["day_before_cutoff"]["file_balance"])
        # What the cutoff leaves out before the feed is the report's
        # left-out rows at the cutoff.
        assert Decimal(mine["left_out"]["total"]) == Decimal(report["left_out"]["cutoff"]["total"])
        # After the commit the ledger on the day before the feed is the bank's
        # balance, which is what the preview read there before the import.
        stats = ok(post(harness.client, path, request))
        (after,) = stats["reconciliation"]
        feed = {b["kind"]: b for b in after["balances"]}["day_before_feed"]
        assert Decimal(feed["ledger_balance"]) == Decimal(check["ledger_balance"])
        assert Decimal(feed["ledger_balance"]) == starting.BANK - starting.ROWS_SUM
        assert Decimal(check["file_balance"]) == Decimal(feed["file_balance"])
        assert after["status"] == "explained"

    def test_an_imported_opening_balance_is_never_the_reports_starting_balance(
        self, admin_client: TestClient, tmp_path: Path
    ) -> None:
        path, _, _ = self._file(tmp_path / "data")
        stats = ok(post(admin_client, path, {"account_map": {CHECKING: {"create": {}}}}))
        (report,) = stats["reconciliation"]
        assert report["status"] == "matches"
        for point in report["balances"]:
            assert Decimal(point["starting_balance"]) == 0, point["kind"]
            assert Decimal(point["unexplained"]) == 0, point["kind"]
        page = admin_client.get(
            "/transactions", params={"category": "equity.opening_balances"}
        ).json()
        assert [r["amount"] for r in page["items"]] == ["4000.0000"]
        assert stats["overlaps"] == []


class TestAnalyzeBeforeTheAutoLinkPass:
    def test_a_large_import_analyzes_before_the_auto_link_pass(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A large import refreshes the planner's statistics in its own
        transaction before the auto-link pass reads the tables (see
        ``qif_import._ANALYZE_AFTER``); the threshold is lowered here."""
        from sqlalchemy import event

        from purser import db, qif_import, transfers

        body = {"name": "Savings", "type": "savings", "path": "assets.savings"}
        assert admin_client.post("/accounts", json=body).status_code == 201
        monkeypatch.setattr(qif_import, "_ANALYZE_AFTER", 1)
        seen: list[str] = []
        original = transfers.auto_link_pass

        def recorded(session: Any, **kwargs: Any) -> Any:
            seen.append("auto_link_pass")
            return original(session, **kwargs)

        monkeypatch.setattr(transfers, "auto_link_pass", recorded)

        def statement(conn: Any, cursor: Any, sql: str, *args: Any) -> None:
            if sql.strip().upper().startswith("ANALYZE"):
                seen.append(sql.strip())

        engine = db.get_engine()
        event.listen(engine, "before_cursor_execute", statement)
        try:
            qif = (
                "!Account\nNSavings\nTBank\n^\n!Type:Bank\n"
                "D1/2/2023\nT12.00\nPSynthetic Interest\nLInterest\n^\n"
            )
            ok(
                admin_client.post(
                    "/import/qif",
                    json={"content": qif, "account_map": {"Savings": "assets.savings"}},
                )
            )
        finally:
            event.remove(engine, "before_cursor_execute", statement)
        assert seen == ["ANALYZE transactions, postings", "auto_link_pass"]
