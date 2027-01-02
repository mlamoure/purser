"""Needs attention journey in a browser (#1878).

The setup drill runs this on its throwaway account with the demo bank feed.
For a locally seeded server, pass the two fixture payees to `exercise`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

Add = Callable[[str, str, bool, str], object]


def sign_in(page: Any, base: str, email: str, password: str) -> None:
    page.goto(base)
    page.get_by_label("Email", exact=True).fill(email)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.get_by_role("heading", level=1, name="Overview").wait_for()


def open_from_overview(page: Any) -> None:
    page.get_by_role("navigation", name="Main").get_by_role(
        "link", name=re.compile("^Needs attention")
    ).click()
    page.get_by_role("heading", level=1, name="Needs attention").wait_for()


def exercise(
    page: Any,
    uncategorized: str,
    match: str,
    category: str,
    *,
    before_filing: Callable[[], None] | None = None,
) -> None:
    """Start on Overview. Drive the category and match through their row controls."""
    from playwright.sync_api import expect

    open_from_overview(page)
    # The demo feed repeats payees. File one purchase and check the count drops by one.
    picker = page.get_by_role("combobox", name=f"Category for {uncategorized}", exact=True).first
    expect(picker).to_be_visible()
    waiting = page.get_by_text(re.compile(r"^\d+ waiting for you$"))
    before = int(waiting.inner_text().split()[0])
    if before_filing is not None:
        before_filing()
    picker.select_option(category)
    expect(picker).to_have_value(category)
    expect(waiting).to_have_text(f"{before - 1} waiting for you")

    line = page.get_by_role("button", name=re.compile(f"^{re.escape(match)}"))
    expect(line).to_have_attribute("aria-expanded", "false")
    actions = line.locator("..")
    actions.get_by_role("button", name="Confirm match", exact=True).click()
    expect(actions.get_by_text("Confirmed.", exact=True)).to_be_visible()
    expect(actions.get_by_role("button", name="Undo", exact=True)).to_be_visible()
    if before > 2:
        expect(waiting).to_have_text(f"{before - 2} waiting for you")
    else:
        expect(page.get_by_text("Nothing waiting", exact=True)).to_be_visible()


def _seed_for_drill(request: Any, base: str) -> tuple[str, str, str]:
    """Use the release drill's synthetic feed and an isolated test payment."""

    def call(method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        response = request.fetch(base + path, method=method, data=data)
        assert response.ok, f"{method} {path}: {response.text()[:300]}"
        return response.json()

    rows = call("GET", "/transactions/review-batch?reason=uncategorized&attention=true&limit=25")
    recent = next(
        (row for row in rows["rows"] if row.get("is_split") is False and row.get("account")),
        None,
    )
    assert recent is not None, "the demo bank feed gave no recent uncategorized transaction"
    category = next(
        item["path"]
        for item in call("GET", "/categories")
        if item["path"].startswith("expenses.") and not item["path"].endswith(".uncategorized")
    )
    tag = uuid.uuid4().hex[:8]
    payee = f"Example water {tag}"
    today = date.fromisoformat(call("GET", "/clock")["ledger_today"])
    account = call(
        "POST",
        "/accounts",
        {
            "name": f"Example cash {tag}",
            "type": "cash",
            "path": f"assets.attention_{tag}",
        },
    )
    call(
        "POST",
        "/schedules",
        {
            "account": account["id"],
            "payee": payee,
            "amount": "-180.00",
            "category": category,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today.isoformat(),
            "autopost_policy": "wait_for_match",
        },
    )
    call(
        "POST",
        "/import/csv",
        {
            "content": f"Date,Payee,Amount\n{today},{payee},-95.00\n",
            "account_map": {"__default__": account["path"]},
        },
    )
    call("POST", "/matching/run")
    return recent["payee"] or recent["description"] or "Transaction", payee, category


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    with browser.new_context() as context:
        page = context.new_page()
        page.set_default_timeout(20000)
        what = "file a category and confirm a match from Needs attention"
        try:
            sign_in(page, base, admin_email, admin_password)
            data = _seed_for_drill(context.request, base)
            page.reload()
            exercise(page, *data)
        except Exception as exc:
            add("J19", what, False, str(exc)[:350])
            return False
        add("J19", what, True, "")
        return True
