"""A file import names a bounded number of accounts and categories (issue #975).

The preview builds about 6 KiB for each account a file names and about 2 KiB
for each category, and a file could name one per row: 500,000 accounts with
one row each cost 3.3 GiB from a ``read`` token before the answer was refused
as too large. The QIF and CSV readers now stop at the first account past
``MAX_FILE_ACCOUNTS`` (2,000) or category past ``MAX_FILE_CATEGORIES``
(20,000); a file read beforehand (Quicken) is counted before any per-account
work, and so are the request's ``account_map`` and ``account_options``.

Everything here is synthetic.
"""

import tracemalloc
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import qif_import
from purser.core import qif as core_qif
from purser.ledger import LedgerError

# The ceilings, as the docs state them (pinned to the code below).
ACCOUNTS = 2_000
CATEGORIES = 20_000


def _read(content: str, fmt: str = "qif") -> core_qif.QifFile:
    return qif_import._parse_content(
        content, fmt=fmt, date_format="ymd" if fmt == "csv" else "mdy", column_map=None
    )


def _accounts_qif(count: int) -> str:
    return "".join(
        f"!Account\nNAcct {i}\nTBank\n^\n!Type:Bank\nD3/1'25\nT-5.00\nPA\nLFood\n^\n"
        for i in range(count)
    )


_CSV_ROW = "Date,Payee,Amount,Category,Account\n2025-03-01,A,-5.00,Food,Checking\n"


def _rows_qif(labels: list[str]) -> str:
    rows = "".join(f"D3/1'25\nT-5.00\nPA\nL{label}\n^\n" for label in labels)
    return "!Account\nNChecking\nTBank\n^\n!Type:Bank\n" + rows


class TestTheReadersStopAtTheCeiling:
    def test_the_ceilings_are_the_documented_ones(self) -> None:
        assert (core_qif.MAX_FILE_ACCOUNTS, core_qif.MAX_FILE_CATEGORIES) == (ACCOUNTS, CATEGORIES)

    def test_a_file_of_many_one_row_accounts_is_refused_while_it_is_read(self) -> None:
        """The review's shape, at a tenth of its size: 50,000 accounts with
        one row each. The reader stops at account 2,001, so memory stays at
        what that much of the file costs."""
        content = _accounts_qif(50_000)
        tracemalloc.start()
        try:
            with pytest.raises(LedgerError) as refused:
                _read(content)
            peak = tracemalloc.get_traced_memory()[1] / 2**20
        finally:
            tracemalloc.stop()
        detail = str(refused.value)
        assert f"more than {ACCOUNTS:,} accounts" in detail and "in parts" in detail
        # Measured: about 2 MiB; before #975 the whole file was read.
        assert peak < 24, f"{peak:.0f} MiB"

    def test_the_account_ceiling_is_exact(self) -> None:
        assert len(_read(_accounts_qif(ACCOUNTS)).transactions) == ACCOUNTS
        with pytest.raises(LedgerError, match="accounts"):
            _read(_accounts_qif(ACCOUNTS + 1))

    def test_transfer_targets_are_accounts_the_file_names(self) -> None:
        # Checking itself is one account; the targets fill the rest.
        targets = [f"[Other {i}]" for i in range(ACCOUNTS - 1)]
        assert len(_read(_rows_qif(targets)).transactions["Checking"]) == ACCOUNTS - 1
        with pytest.raises(LedgerError, match="transfer targets"):
            _read(_rows_qif([*targets, "[One more]"]))

    def test_categories_and_classes_are_bounded(self) -> None:
        for what, label in (("categories", "Food {}"), ("tags", "Food/Trip {}")):
            labels = [label.format(i) for i in range(CATEGORIES)]
            assert len(_read(_rows_qif(labels)).transactions["Checking"]) == CATEGORIES
            with pytest.raises(LedgerError, match=what) as refused:
                _read(_rows_qif([*labels, "Fuel/One more"]))
        assert "class" in str(refused.value)

    def test_split_lines_name_accounts_and_categories_too(self) -> None:
        lines = "".join(f"S[Other {i}]\n$-1\n" for i in range(ACCOUNTS))
        content = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            f"D3/1'25\nT-{ACCOUNTS}\nPA\nL--Split--\n{lines}^\n"
        )
        with pytest.raises(LedgerError, match="accounts"):
            _read(content)

    def test_a_csv_account_column_is_bounded(self) -> None:
        rows = "".join(f"2025-03-01,A,-5.00,Acct {i}\n" for i in range(ACCOUNTS + 1))
        with pytest.raises(LedgerError, match="accounts"):
            _read("Date,Payee,Amount,Account\n" + rows, fmt="csv")
        _read("Date,Payee,Amount,Account\n" + rows.rsplit("2025-03-01", 1)[0], fmt="csv")

    def test_a_file_read_beforehand_is_counted_before_any_account_work(self) -> None:
        parsed = core_qif.parse(_accounts_qif(ACCOUNTS + 1))
        with pytest.raises(LedgerError, match="accounts"):
            qif_import._parse_content(
                "", fmt="quicken", date_format="mdy", column_map=None, parsed=parsed
            )
        with pytest.raises(LedgerError, match="accounts"):
            qif_import.check_file_accounts(ACCOUNTS + 1)
        qif_import.check_file_accounts(ACCOUNTS)

    def test_the_whole_file_investment_half_checks_where_its_file_arrives(self) -> None:
        """The investment half of a register request reads its own copy of
        the data file; it is counted before its per-account lookups."""
        from types import SimpleNamespace

        from purser import quicken_investments

        source = SimpleNamespace(accounts=[SimpleNamespace(name=f"A{i}") for i in range(2_001)])
        with pytest.raises(LedgerError, match="accounts"):
            quicken_investments._whole_file_request(
                None,  # type: ignore[arg-type]
                source,  # type: ignore[arg-type]
                {},
                {},
                quicken_investments.WholeFileOptions(),
                created=False,
            )

    def test_the_request_maps_are_bounded(self) -> None:
        big = {f"Acct {i}": None for i in range(ACCOUNTS + 1)}
        with pytest.raises(LedgerError, match="account_map has 2,001 entries"):
            qif_import.check_request_accounts(big)
        with pytest.raises(LedgerError, match="account_options has 2,001 entries"):
            qif_import.check_request_accounts({}, big)
        qif_import.check_request_accounts(dict(list(big.items())[:ACCOUNTS]))

    def test_the_category_map_is_bounded_where_every_route_checks_it(self) -> None:
        """#1006: as many entries as a file may name categories; the check
        every route reaches before it looks a target up (the target check
        itself, and the balance-only names every route checks first)."""
        big = {f"Category {i}": "expenses.x" for i in range(CATEGORIES + 1)}
        refusal = "category_map has 20,001 entries; one import takes at most 20,000"
        with pytest.raises(LedgerError, match=refusal):
            qif_import.check_request_accounts(None, category_map=big)
        with pytest.raises(LedgerError, match=refusal):
            qif_import.check_balance_only(None, big)
        with pytest.raises(LedgerError, match=refusal):
            qif_import.category_map_errors(None, big)  # type: ignore[arg-type]
        qif_import.check_request_accounts(None, category_map=dict(list(big.items())[:CATEGORIES]))


def _post(client: TestClient, content: str, account_map: dict[str, Any]) -> Any:
    return client.post("/import/qif/preview", json={"content": content, "account_map": account_map})


class TestThroughTheRoutes:
    def test_too_many_accounts_is_a_worded_422(self, admin_client: TestClient) -> None:
        resp = _post(admin_client, _accounts_qif(ACCOUNTS + 1), {})
        assert resp.status_code == 422, resp.text
        assert f"more than {ACCOUNTS:,} accounts" in resp.json()["detail"]

    def test_too_many_account_map_entries_is_a_worded_422(self, admin_client: TestClient) -> None:
        resp = _post(
            admin_client,
            _rows_qif(["Food"]),
            {f"Acct {i}": f"assets.acct{i}" for i in range(ACCOUNTS + 1)},
        )
        assert resp.status_code == 422, resp.text
        assert "account_map has 2,001 entries" in resp.json()["detail"]

    @pytest.mark.parametrize("route", ["/import/qif/preview", "/import/csv/preview", "/import/qif"])
    def test_too_many_category_map_entries_is_a_worded_422(
        self, admin_client: TestClient, route: str
    ) -> None:
        """#1006: the previews took ``category_map`` with no limit, and the
        target check cost one query per distinct target."""
        csv = route.startswith("/import/csv")
        resp = admin_client.post(
            route,
            json={
                "content": _CSV_ROW if csv else _rows_qif(["Food"]),
                "account_map": {},
                "category_map": {f"C{i}": f"expenses.x{i}" for i in range(CATEGORIES + 1)},
            },
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == (
            "category_map has 20,001 entries; one import takes at most 20,000, as many as a "
            "file may name categories"
        )

    def test_the_targets_are_looked_up_in_one_query(self, admin_client: TestClient) -> None:
        """The largest map a request may bring, every target distinct and
        new: one lookup for all of them, not one per target (#1006: 20,000
        targets cost 7 s, 80,000 cost 30 s)."""
        from sqlalchemy import event

        from purser.db import get_engine

        statements: list[str] = []

        def count(*args: Any) -> None:
            statements.append(args[2])

        def preview(entries: int) -> tuple[Any, int]:
            statements.clear()
            event.listen(get_engine(), "before_cursor_execute", count)
            try:
                resp = admin_client.post(
                    "/import/qif/preview",
                    json={
                        "content": _rows_qif(["Food"]),
                        "category_map": {f"C{i}": f"expenses.x{i}" for i in range(entries)},
                    },
                )
            finally:
                event.remove(get_engine(), "before_cursor_execute", count)
            return resp, len(statements)

        resp, without = preview(0)
        assert resp.status_code == 200, resp.text
        resp, with_map = preview(CATEGORIES)
        assert resp.status_code == 200, resp.text
        # The bound is the statement count, which load does not move (#1018):
        # one query per target cost about 7 s for these 20,000.
        assert with_map - without <= 1, f"{with_map - without} more statements"

    def test_one_query_refuses_what_one_lookup_each_refused(self, admin_client: TestClient) -> None:
        """The same refusals as the per-target lookup: an account, a system
        account, a malformed path, a path that does not exist outside income
        and expenses; and none for an existing category or a new one."""
        admin_client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        )
        admin_client.post(
            "/categories",
            json={"name": "Food", "type": "category_expense", "path": "expenses.food"},
        )
        resp = admin_client.post(
            "/import/qif/preview",
            json={
                "content": _rows_qif(["Food"]),
                "category_map": {
                    "Mine": "expenses.food",
                    "New": " expenses.new_one ",
                    "Account": "assets.checking",
                    "System": "equity.opening_balances",
                    "Malformed": "expenses..x",
                    "Elsewhere": "liabilities.nothing",
                },
            },
        )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert detail.startswith("category_map['Account']: assets.checking is an account")
        assert "(and 3 more)" in detail
