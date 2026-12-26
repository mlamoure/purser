"""Usability journey for how a scheduled transaction is matched, in a real
browser (#1622).

``run_setup_drill.py`` runs it on every release, after the sorting journey. It
starts on Overview and uses only what is on screen, never a typed route.

  J12  a person creates a scheduled transaction that looks for two bank texts,
       one of them read from the form's own list of recent bank transactions,
       and sees that bank transaction marked as a match before saving

It leaves the one scheduled transaction it added. On its own, against a Purser
with an account that has recent bank transactions:

  uv run --group e2e python tests/e2e/schedule_journeys.py \\
      http://localhost:8000 admin@example.com ADMIN-PASSWORD
"""

from __future__ import annotations

import re
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

# (id, what, ok, detail): Report.add in run_setup_drill.py.
Add = Callable[[str, str, bool, str], object]
WAIT_MS = 20000
PAYEE = "Zinnia Example Water"


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    """Run the journey and ``add`` its check; False when it fails."""
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)
    what_it_is = page.get_by_role("region", name="What it is")
    when = page.get_by_role("region", name="When it happens")
    matching = page.get_by_role("region", name="How Purser matches it to a transaction")
    recent = matching.get_by_role("region", name="Recent bank transactions on this account")
    # The header is the table's first row.
    rows = recent.get_by_role("row")

    def account_with_bank_transactions() -> None:
        account = what_it_is.get_by_label("Account", exact=True)
        account.wait_for()
        for index in range(account.locator("option").count()):
            account.select_option(index=index)
            settled = rows.nth(1).or_(recent.get_by_text(re.compile("^None in the last")))
            settled.wait_for()
            page.wait_for_load_state("networkidle")
            if rows.count() > 1:
                return
        raise AssertionError("no account has recent bank transactions")

    def schedule_with_two_texts() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        sidebar = page.get_by_role("navigation", name="Main")
        sidebar.get_by_role("link", name="Bills & income", exact=True).click()
        page.get_by_role("button", name="New scheduled transaction").click()

        account_with_bank_transactions()
        cells = rows.nth(1).get_by_role("cell")
        day = datetime.strptime(cells.nth(0).inner_text().strip(), "%b %d, %Y").date()
        # The payee alone: a description may follow it in the cell, and Purser
        # looks for a text in the payee or in the description, not across both.
        bank_text = cells.nth(1).evaluate("cell => cell.firstChild.textContent").strip()

        what_it_is.get_by_label("Payee").fill(PAYEE)
        what_it_is.get_by_label("Amount (negative = money out)").fill("-42.00")
        # Due every week on that transaction's weekday, so its date agrees.
        when.get_by_label("Repeats").select_option(label="Weekly")
        when.get_by_label("Weekday").select_option(label=day.strftime("%A"))
        when.get_by_label("Starts from").fill(day.isoformat())
        matching.get_by_label("Amount", exact=True).select_option(label="Any amount")
        matching.get_by_label("Bank text", exact=True).select_option(label="Contains any of")
        matching.get_by_label("Bank text 1", exact=True).fill("ZINNIA WATER")
        expect(rows.nth(1)).to_contain_text("bank text differs")
        matching.get_by_role("button", name="Add text").click()
        matching.get_by_label("Bank text 2", exact=True).fill(bank_text)
        expect(rows.nth(1)).to_contain_text(re.compile(r"matches$"))
        expect(recent.get_by_role("status")).to_have_text(re.compile(r"^[1-9]\d* of \d+ match$"))

        page.get_by_role("button", name="Create", exact=True).click()
        expect(matching).to_have_count(0)
        page.get_by_role("button", name=PAYEE).first.wait_for()

    id_, what = "J12", "a scheduled transaction shows which bank transactions it matches"
    try:
        schedule_with_two_texts()
    except Exception as exc:
        page.screenshot(path=str(Path(tempfile.gettempdir()) / f"purser-journey-{id_}.png"))
        add(id_, what, False, f"{type(exc).__name__}: {str(exc)[:300]} (at {page.url})")
        return False
    add(id_, what, True, "")
    return True


def main() -> int:
    from playwright.sync_api import sync_playwright

    if len(sys.argv) != 4:
        print(__doc__)
        return 2

    def add(id_: str, what: str, ok: bool, detail: str) -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {id_} {what} {detail}".rstrip(), flush=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            return 0 if run(browser, sys.argv[1], sys.argv[2], sys.argv[3], add) else 1
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
