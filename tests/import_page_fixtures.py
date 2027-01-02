"""The Import page's test answers, made by the API itself (#1127 review).

The page's tests (frontend/src/pages/ImportPage.test.tsx) answer its calls
with these previews and results, recorded from the backend on synthetic
files, never with hand-written shapes: a mock that drifts from the API let
a broken path pass before. ``tests/test_import_page_fixtures.py`` fails
when a checked-in file no longer matches what the API answers; to rewrite
them run ``uv run python scripts/export_import_page_fixtures.py``.

Every name, date and amount is invented. The clock is pinned to one day so
the files do not change from one day to the next; ids are renumbered in the
order they appear.
"""

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.test_qif import _seed_feed_flat

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "frontend" / "src" / "test" / "import-fixtures"
# The ledger day every fixture is recorded on.
DAY = datetime(2026, 11, 17, 12, tzinfo=UTC)

QIF = """!Account
NEveryday Checking
TBank
^
NRainy Day Savings
TBank
^
!Account
NEveryday Checking
TBank
^
!Type:Bank
D01/05/2026
T1500.00
PSynthetic Employer
LSalary
C*
^
D02/03/2026
T-42.10
PSynthetic Grocer
LGroceries
^
D03/09/2026
T-18.40
PSynthetic Cafe
LDining/Beach trip
C*
^
D04/01/2026
T-200.00
PSynthetic Transfer
L[Rainy Day Savings]
C*
^
D11/10/2026
T-25.00
PSynthetic Check 102
LGifts/Beach trip:Birthday
^
!Account
NRainy Day Savings
TBank
^
!Type:Bank
D04/01/2026
T200.00
PSynthetic Transfer
L[Everyday Checking]
C*
^
"""

CSV = """Date,Payee,Amount
2026-03-01,Synthetic Employer,900.00
2026-03-03,Synthetic Grocer,-25.00
2026-03-04,Synthetic Cafe,-4.50
"""

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def normalize(value: Any) -> Any:
    """The answer with every id renumbered in order of appearance."""
    text = json.dumps(value, sort_keys=True)
    ids: dict[str, str] = {}

    def renumber(match: re.Match[str]) -> str:
        found = match.group(0)
        ids.setdefault(found, f"00000000-0000-0000-0000-{len(ids) + 1:012d}")
        return ids[found]

    return json.loads(_UUID.sub(renumber, text))


def _ok(resp: Any) -> Any:
    assert resp.status_code == 200, resp.text
    return resp.json()


def _upload(
    client: TestClient, path: Path, request: dict[str, Any], *, commit: bool, headers: Any = None
) -> Any:
    with path.open("rb") as handle:
        return client.post(
            "/import/quicken" if commit else "/import/quicken/preview",
            files={"file": ("data", handle, "application/octet-stream")},
            data={"request": json.dumps(request)},
            headers=headers,
        )


def _send(suggested: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in suggested.items() if key != "review"}


def _account(client: TestClient, name: str, type_: str, path: str) -> None:
    resp = client.post("/accounts", json={"name": name, "type": type_, "path": path})
    assert resp.status_code == 201, resp.text


def record(client: TestClient, quicken_file: Path, member: dict[str, str]) -> dict[str, Any]:
    """Every answer the page's tests use, by fixture name."""
    out: dict[str, Any] = {"qif.file": QIF, "csv.file": CSV}
    _account(client, "Everyday Checking", "checking", "assets.everyday_checking")

    # QIF: one account matched, one created, a transfer, an old uncleared row.
    first = _ok(client.post("/import/qif/preview", json={"content": QIF}))
    suggested = _send(first["suggested_request"])
    body = {"content": QIF, **suggested}
    out["qif.preview_first"] = first
    out["qif.preview_suggested"] = _ok(client.post("/import/qif/preview", json=body))
    out["qif.result"] = _ok(client.post("/import/qif", json=body))

    # A bank CSV that names no account: the person names the new account.
    first = _ok(client.post("/import/csv/preview", json={"content": CSV}))
    request = {
        **_send(first["suggested_request"]),
        "account_map": {"__default__": {"create": {"name": "Example Bank", "type": "checking"}}},
    }
    out["csv.preview_first"] = first
    out["csv.preview_created"] = _ok(
        client.post("/import/csv/preview", json={"content": CSV, **request})
    )
    # The same file sent to an account picked by hand: one with a bank feed, a
    # card, and a card to create, each as picked and then with what that preview
    # suggests (#1700). The feed's two rows cancel out, so the Quicken answers'
    # net worth does not see them.
    _account(client, "Second Checking", "checking", "assets.second_checking")
    _account(client, "Example Card", "credit_card", "liabilities.example_card")
    for amount in ("-12.00", "12.00"):
        _seed_feed_flat(
            account_path="assets.second_checking",
            when=date(2026, 3, 6),
            tag=f"import-page-feed{amount}",
            amount=amount,
        )
    picks: dict[str, Any] = {
        "feed": "assets.second_checking",
        "card": "liabilities.example_card",
        "new_card": {"create": {"name": "New Card", "type": "credit_card"}},
    }
    for name, target in picks.items():
        body = {"content": CSV, "account_map": {"__default__": target}}
        picked = _ok(client.post("/import/csv/preview", json=body))
        out[f"csv.preview_{name}_picked"] = picked
        body = {"content": CSV, **_send(picked["suggested_request"])}
        out[f"csv.preview_{name}"] = _ok(client.post("/import/csv/preview", json=body))
    out["csv.result"] = _ok(client.post("/import/csv", json={"content": CSV, **request}))

    # A Quicken file with investment accounts, one fund without a ticker: a
    # member's first preview, then an admin's three previews and the commit.
    member_first = _ok(
        _upload(client, quicken_file, {"investments": {}}, commit=False, headers=member)
    )
    out["quicken.member_preview_first"] = member_first
    out["quicken.member_preview_suggested"] = _ok(
        _upload(
            client,
            quicken_file,
            _send(member_first["suggested_request"]),
            commit=False,
            headers=member,
        )
    )
    first = _ok(_upload(client, quicken_file, {"investments": {}}, commit=False))
    suggested = _send(first["suggested_request"])
    out["quicken.preview_first"] = first
    out["quicken.preview_suggested"] = _ok(_upload(client, quicken_file, suggested, commit=False))
    with_symbol = {
        **suggested,
        "investments": {
            **suggested["investments"],
            "security_map": {"EXAMPLE PLAN FUND": "EXPLAN"},
            "skip_providers": ["EXPLAN"],
        },
    }
    out["quicken.preview_symbol"] = _ok(_upload(client, quicken_file, with_symbol, commit=False))
    out["quicken.result"] = _ok(_upload(client, quicken_file, with_symbol, commit=True))
    return {name: normalize(answer) for name, answer in out.items()}


def files(recorded: dict[str, Any]) -> dict[str, str]:
    """The fixture files, by name: one JSON file per file type."""
    by_kind: dict[str, dict[str, Any]] = {}
    for name, answer in recorded.items():
        kind, what = name.split(".", 1)
        by_kind.setdefault(kind, {})[what] = answer
    return {
        f"{kind}.json": json.dumps(answers, indent=1, sort_keys=True) + "\n"
        for kind, answers in sorted(by_kind.items())
    }


def fixed_day() -> date:
    return DAY.date()
