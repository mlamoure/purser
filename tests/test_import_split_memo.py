"""A split row's description is built and normalized once per row (#1088).

For every transfer line of a split row the planner (``qif_import._collect``)
used to build a new copy of the row's payee and memo, a second, longer copy
(the line's own key ``split:<other>:<description>``), keep both, and
normalize the longer one: work and memory grew with lines times memo length,
so a file under 1 MiB (one row, a 512 KiB memo, 1,000 transfer lines) took
minutes and about 1 GiB in a ``read``-scope preview. Now the row's
description and its normalized form are made once and shared by its lines.

The hashed text is unchanged: the content hashes of a split row with
transfer lines are pinned to what the planner gave before the change, for a
QIF file and for a Quicken data file, so a file imported before still adds
nothing. The work bound counts characters normalized, not seconds, so a busy
runner cannot make it flake.

Everything is synthetic.
"""

import hashlib
import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import qif_import
from purser.core import ledger as core_ledger
from purser.core import qif as core_qif
from purser.core import quicken_mac
from tests.quicken_store import Line, QuickenStore
from tests.test_import_pairing import _test_keys

# A split row with a category line and three transfer lines, two of them
# identical (the second takes the next occurrence of the one-leg identity),
# and a row whose lines all move money (the first line carries the row).
QIF = (
    "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
    "D03/04/2025\nT-100.00\nPSynthetic Store\nMSynthetic memo, ref 7\n"
    "SGroceries\n$-30.00\nS[Savings]\n$-20.00\nS[Savings]\n$-20.00\nS[Card]\n$-30.00\n^\n"
    "D03/05/2025\nT-50.00\nPSynthetic Carrier\nMAll lines move\n"
    "S[Savings]\n$-25.00\nS[Card]\n$-25.00\n^\n"
)

# sha256 of _fingerprint() for each fixture, as the planner on main computed
# it before #1088 (commit 34e9ee70).
PINNED_QIF = "7c908a6607368a686c537880038fc4ea61a11f77b719c3bb9c3fcc6e6cb38be5"
PINNED_QUICKEN = "73f7e2d205961ed9d833d9fc8832f74d5b52efd6b96c5edfd396650abddcfba7"


@pytest.fixture
def keys() -> Iterator[None]:
    with _test_keys():
        yield


def _fingerprint(collected: Any) -> str:
    """Every identity the planner gives the file: what it looks up, each
    leg's one-leg and whole-row identity, the transfers and the rows."""
    legs = sorted(
        [leg.qif_name, leg.other_name, str(leg.amount), leg.flat_hash, leg.row_hash or ""]
        for group in collected.groups
        for leg in group.legs
    )
    shape = {
        "all": sorted(collected.all_hashes),
        "legs": legs,
        "groups": sorted(group.transfer_hash for group in collected.groups),
        "rows": sorted(item.content_hash for item in collected.row_items),
    }
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()


def _quicken_file(directory: Path, *, memo: str, lines: int) -> Path:
    """A Quicken data file: one Checking row with a category line and
    ``lines`` transfer lines to Savings, each linked to its Savings row."""
    store = QuickenStore(directory / "data")
    checking = store.add_account("Checking")
    savings = store.add_account("Savings", "SAVINGS")
    groceries = store.add_category("Groceries")
    amount = f"-{30 + 20 * lines}.00"
    _, (_, *outs) = store.row(
        checking,
        date(2025, 3, 4),
        amount,
        payee="Synthetic Store",
        memo=memo,
        lines=[Line("-30.00", groceries), *(Line("-20.00") for _ in range(lines))],
    )
    for out in outs:
        _, (into,) = store.row(savings, date(2025, 3, 4), "20.00", payee="Synthetic Store")
        store.link(out, into)
    return store.close()


def _big_qif(memo: str, lines: int) -> str:
    splits = "".join("S[Savings]\n$-1.00\n" for _ in range(lines))
    return (
        "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
        f"D03/04/2025\nT-{lines}.00\nPSynthetic Store\nM{memo}\n{splits}^\n"
    )


@pytest.fixture
def normalized_chars(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Counts the characters ``normalize_payee`` is handed, everywhere."""
    seen = [0]
    real = core_ledger.normalize_payee

    def counting(name: str) -> str:
        seen[0] += len(name)
        return real(name)

    monkeypatch.setattr(core_ledger, "normalize_payee", counting)
    return seen


class TestHashesUnchanged:
    def test_a_qif_split_row_hashes_as_before(self, keys: None) -> None:
        collected = qif_import._collect(core_qif.parse(QIF), {})
        assert _fingerprint(collected) == PINNED_QIF

    def test_a_quicken_split_row_hashes_as_before(self, keys: None, tmp_path: Path) -> None:
        path = _quicken_file(tmp_path, memo="Synthetic memo, ref 7", lines=2)
        parsed = quicken_mac.to_qif_file(quicken_mac.read(path))
        assert _fingerprint(qif_import._collect(parsed, {})) == PINNED_QUICKEN


MEMO = "synthetic memo text " * 3_200  # 64,000 characters
LINES = 400


class TestWorkPerRow:
    """The planner's work on a row grows with the file, not with lines times
    memo length: the memo is normalized about once, and every line of the
    row shares one normalized copy."""

    def test_qif(self, keys: None, normalized_chars: list[int]) -> None:
        parsed = core_qif.parse(_big_qif(MEMO, LINES))
        normalized_chars[0] = 0
        collected = qif_import._collect(parsed, {})
        assert normalized_chars[0] < 3 * len(MEMO)  # was about LINES * len(MEMO)
        legs = [leg for group in collected.groups for leg in group.legs]
        assert len(legs) == LINES
        assert len({id(leg.flat_text) for leg in legs}) == 1
        assert len({id(leg.description) for leg in legs}) == 1

    def test_quicken(self, keys: None, normalized_chars: list[int], tmp_path: Path) -> None:
        path = _quicken_file(tmp_path, memo=MEMO, lines=LINES)
        parsed = quicken_mac.to_qif_file(quicken_mac.read(path))
        normalized_chars[0] = 0
        qif_import._collect(parsed, {})
        assert normalized_chars[0] < 3 * len(MEMO)


class TestPreviews:
    """The issue's routes with its shape scaled down: each answers, and the
    work it does on the memo is bounded by the file, not by its lines."""

    def test_qif_preview(self, admin_client: TestClient, normalized_chars: list[int]) -> None:
        for name, type_, path in (
            ("Checking", "checking", "assets.checking"),
            ("Savings", "savings", "assets.savings"),
        ):
            resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
            assert resp.status_code == 201, resp.text
        normalized_chars[0] = 0
        resp = admin_client.post(
            "/import/qif/preview",
            json={
                "content": _big_qif(MEMO, LINES),
                "account_map": {"Checking": "assets.checking", "Savings": "assets.savings"},
            },
        )
        assert resp.status_code == 200, resp.text
        assert normalized_chars[0] < 10 * len(MEMO)

    def test_quicken_preview(
        self, admin_client: TestClient, normalized_chars: list[int], tmp_path: Path
    ) -> None:
        for name, type_, path in (
            ("Checking", "checking", "assets.checking"),
            ("Savings", "savings", "assets.savings"),
        ):
            resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
            assert resp.status_code == 201, resp.text
        path = _quicken_file(tmp_path, memo=MEMO, lines=LINES)
        request = {"account_map": {"Checking": "assets.checking", "Savings": "assets.savings"}}
        normalized_chars[0] = 0
        with path.open("rb") as handle:
            resp = admin_client.post(
                "/import/quicken/preview",
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": json.dumps(request)},
            )
        assert resp.status_code == 200, resp.text
        assert normalized_chars[0] < 10 * len(MEMO)


def _rows(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar_one())


def test_an_ordinary_split_file_imported_twice_adds_nothing(
    admin_client: TestClient, migrated_engine: Engine
) -> None:
    for name, type_, path in (
        ("Checking", "checking", "assets.checking"),
        ("Savings", "savings", "assets.savings"),
        ("Example Card", "credit_card", "liabilities.card"),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    request = {
        "content": QIF,
        "account_map": {
            "Checking": "assets.checking",
            "Savings": "assets.savings",
            "Card": "liabilities.card",
        },
        "category_map": {"Groceries": "expenses.groceries"},
    }
    first = admin_client.post("/import/qif", json=request)
    assert first.status_code == 200, first.text
    count = _rows(migrated_engine)
    assert count > 0
    second = admin_client.post("/import/qif", json=request)
    assert second.status_code == 200, second.text
    assert _rows(migrated_engine) == count
