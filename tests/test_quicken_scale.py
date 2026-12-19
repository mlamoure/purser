"""Synthetic scale test for the Quicken for Mac import (issue #810): 30,000
transactions over 50 accounts preview and commit inside the request limits.

The limits a request meets: the upload's size limit
(``PURSER_QUICKEN_MAX_FILE_BYTES``) on the way in, and on the way out the
audit capture limit, above which an API token's response is refused. The
commit writes every row through the audited ledger service, a few
milliseconds each, so this one test takes a couple of minutes; it lives in
its own file so the fast gate runs it only when the import changes.
"""

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import sharing
from purser.config import get_settings
from tests.quicken_store import CLEARED, Line, QuickenStore

ACCOUNTS = 50
TRANSACTIONS = 30_000
START = date(2012, 1, 3)


def build(path: Path, transactions: int = TRANSACTIONS) -> tuple[Path, list[str]]:
    """50 accounts and ``transactions`` register rows over about fourteen
    years: an opening balance each, ordinary rows in four categories, a split
    every 40th row and a transfer to the next account every 15th (two rows,
    often dated a day apart)."""
    store = QuickenStore(path)
    names = [f"Example Account {n:02d}" for n in range(1, ACCOUNTS + 1)]
    accounts = [
        store.add_account(name, "CREDITCARD" if n % 3 == 0 else "CHECKING")
        for n, name in enumerate(names)
    ]
    food = store.add_category("Food")
    categories = [
        store.add_category("Groceries", parent=food),
        store.add_category("Dining", parent=food),
        store.add_category("Utilities"),
        store.add_category("Salary", kind="income"),
    ]
    for account in accounts:
        store.opening(account, START, "1000.00")
    rows = len(accounts)
    n = 0
    while rows < transactions:
        n += 1
        account = accounts[n % ACCOUNTS]
        day = START + timedelta(days=1 + n // 6)
        amount = Decimal((n % 9000) + 100) + Decimal(n % 100) / 100
        if n % 15 == 0 and rows + 2 <= transactions:
            store.transfer(
                account,
                accounts[(n + 1) % ACCOUNTS],
                day,
                str(amount),
                target_day=day + timedelta(days=n % 2),
                payee=f"Synthetic Transfer {n}",
                status=CLEARED,
            )
            rows += 2
        elif n % 40 == 0:
            first = (amount / 2).quantize(Decimal("0.01"))
            store.row(
                account,
                day,
                str(-amount),
                payee=f"Synthetic Store {n % 400}",
                status=CLEARED,
                lines=[
                    Line(str(-first), categories[0]),
                    Line(str(-(amount - first)), categories[2], "second line"),
                ],
            )
            rows += 1
        else:
            income = n % 25 == 0
            store.row(
                account,
                day,
                str(amount if income else -amount),
                payee=f"Synthetic Payee {n % 400}",
                memo=f"row {n}" if n % 7 == 0 else None,
                status=CLEARED,
                category=categories[3 if income else n % 3],
            )
            rows += 1
    return store.close(), names


# Its own time limit (#1444): about 3 minutes on a loaded developer box, and
# CI runs about three times slower.
@pytest.mark.timeout(1200)
def test_thirty_thousand_transactions_over_fifty_accounts(
    admin_client: TestClient, tmp_path: Path
) -> None:
    path, names = build(tmp_path / "data")
    settings = get_settings()
    assert path.stat().st_size < settings.quicken_max_file_bytes
    # An API token, whose responses the audit capture limit applies to.
    raw = admin_client.post("/tokens", json={"name": "importer"}).json()["token"]
    headers = {"Authorization": f"Bearer {raw}"}
    request = {"account_map": {name: {"create": {}} for name in names}}

    def post(url: str) -> Any:
        with path.open("rb") as handle:
            return admin_client.post(
                url,
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": json.dumps(request)},
                headers=headers,
            )

    preview = post("/import/quicken/preview")
    assert preview.status_code == 200, preview.text
    assert len(preview.content) < sharing.MAX_BODY
    body = preview.json()
    assert body["total_transactions"] == TRANSACTIONS
    assert body["file"]["transactions"] == TRANSACTIONS
    assert len(body["accounts"]) == ACCOUNTS
    planned = {a["name"]: a["counts"] for a in body["accounts"]}
    assert sum(c["in_file"] for c in planned.values()) == TRANSACTIONS

    result = post("/import/quicken")
    assert result.status_code == 200, result.text
    assert len(result.content) < sharing.MAX_BODY
    stats = result.json()
    assert stats["per_account"] == planned  # the preview was an exact dry run
    assert stats["opening_balances"] == ACCOUNTS
    # Every row became a ledger row: nothing skipped, nothing left over.
    booked = (
        stats["imported"]
        + stats["opening_balances"]
        + sum(c["transfers"] for c in planned.values())
    )
    assert booked == TRANSACTIONS
    assert stats["skipped"] == 0
    assert len(stats["accounts_created"]) == ACCOUNTS
    # A year end per year of history for every account, and the ledger agrees
    # with the file on each (a transfer dated across a year end is explained,
    # not hidden).
    assert len(stats["reconciliation"]) == ACCOUNTS
    for entry in stats["reconciliation"]:
        assert entry["status"] in ("matches", "explained"), entry["file_account"]
        assert len(entry["balances"]) >= 13
        assert all(Decimal(point["unexplained"]) == 0 for point in entry["balances"])
