"""What tags cost an import (issue #1728, step 4): ten years of 50,000
transactions as QIF, and the 30,000 of ``test_quicken_scale`` as a Quicken for
Mac file, each with and without tags. It measures and prints, so it runs only
when asked, one case to a process for its peak memory:

    RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_import_tags_scale.py -s -k "qif and tagged"
"""

import json
import os
import resource
import sqlite3
import time
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.test_quicken_scale import build

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="measures; run by hand"),
    pytest.mark.timeout(3600),
]

TRANSACTIONS = 50_000
CLASSES = 40
ACCOUNTS = [f"Example Account {n}" for n in range(5)]


def qif(tagged: bool) -> str:
    """A split every 40th row, a transfer (both its sides) every 15th, and a
    class on every third line."""
    lines = 0
    rows: dict[str, list[str]] = {name: [] for name in ACCOUNTS}

    def label(category: str) -> str:
        nonlocal lines
        lines += 1
        return f"{category}/Class {lines % CLASSES}" if tagged and lines % 3 == 0 else category

    for n in range(TRANSACTIONS):
        account, other = ACCOUNTS[n % 5], ACCOUNTS[(n + 1) % 5]
        day = (date(2014, 1, 1) + timedelta(days=n * 3650 // TRANSACTIONS)).strftime("%m/%d/%Y")
        amount = f"{n % 900 + 1}.{n % 100:02d}"
        head = f"D{day}\nPSynthetic Payee {n % 400}\nC*\n"
        if n % 15 == 0:
            rows[account].append(f"{head}T-{amount}\nL{label(f'[{other}]')}\n^")
            rows[other].append(f"{head}T{amount}\nL[{account}]\n^")
        elif n % 40 == 0:
            split = f"S{label('Food:Groceries')}\n$-{amount}\nS{label('Home')}\n$-5.00"
            total = f"{n % 900 + 6}.{n % 100:02d}"
            rows[account].append(f"{head}T-{total}\n{split}\n^")
        else:
            category = label(("Food:Dining", "Utilities", "Fuel")[n % 3])
            rows[account].append(f"{head}T-{amount}\nL{category}\n^")
    return "".join(
        f"!Account\nN{name}\nTBank\n^\n!Type:Bank\n" + "\n".join(found) + "\n"
        for name, found in rows.items()
    )


def tag_lines(path: Path) -> None:
    """Forty tags, on every third line of a synthetic Quicken for Mac file."""
    with sqlite3.connect(path) as db:
        for n in range(CLASSES):
            db.execute("INSERT INTO ZTAG (Z_ENT, ZNAME) VALUES (23, ?)", (f"Class {n}",))
        first = db.execute("SELECT min(Z_PK) FROM ZTAG WHERE Z_ENT = 23").fetchone()[0]
        db.execute(
            "INSERT INTO Z_7USERTAGS SELECT Z_PK, ? + Z_PK / 3 % ?"
            " FROM ZCASHFLOWTRANSACTIONENTRY WHERE Z_PK % 3 = 0",
            (first, CLASSES),
        )


def peak() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def measure(name: str, send: Callable[[bool], Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for step in ("preview", "commit"):
        before, start = peak(), time.perf_counter()
        response = send(step == "preview")
        took = time.perf_counter() - start
        assert response.status_code == 200, response.text
        found = response.json()
        print(f"\n{name} {step}: {took:.1f} s, peak {before:.0f} -> {peak():.0f} MiB", flush=True)
    print({k: found[k] for k in ("new_transactions", "transfers_created")}, flush=True)
    tags = found.get("tags", [])
    print(f"tags {len(tags)} on {sum(t['transactions'] for t in tags)}", flush=True)
    return found


@pytest.mark.parametrize("tagged", [False, True], ids=["plain", "tagged"])
def test_qif(admin_client: TestClient, tagged: bool) -> None:
    content = qif(tagged)
    body = {"content": content, "account_map": {name: {"create": {}} for name in ACCOUNTS}}

    def send(preview: bool) -> Any:
        return admin_client.post(f"/import/qif{'/preview' if preview else ''}", json=body)

    measure(f"qif {'tagged' if tagged else 'plain'}, {len(content) / 2**20:.1f} MiB", send)


@pytest.mark.parametrize("tagged", [False, True], ids=["plain", "tagged"])
def test_quicken_for_mac(admin_client: TestClient, tmp_path: Path, tagged: bool) -> None:
    path, names = build(tmp_path / "data")
    if tagged:
        tag_lines(path)
    request = json.dumps({"account_map": {name: {"create": {}} for name in names}})

    def send(preview: bool) -> Any:
        with path.open("rb") as handle:
            return admin_client.post(
                f"/import/quicken{'/preview' if preview else ''}",
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": request},
            )

    measure(f"quicken {'tagged' if tagged else 'plain'}", send)
