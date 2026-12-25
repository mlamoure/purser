"""Usability journey for sorting transactions by a column, in a real browser
(#1589).

``run_setup_drill.py`` runs it on every release, after the selection journey. It
starts on Overview and uses only what is on screen, never a typed route.

  J11  a person sorts Transactions by payee and an account's register by amount,
       reloads and keeps the order, and Date brings the usual one back

It changes nothing. On its own, against a Purser with an account that has at
least one transaction:

  uv run --group e2e python tests/e2e/sort_journeys.py \\
      http://localhost:8000 admin@example.com ADMIN-PASSWORD
"""

from __future__ import annotations

import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

# (id, what, ok, detail): Report.add in run_setup_drill.py.
Add = Callable[[str, str, bool, str], object]
WAIT_MS = 20000


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    """Run the journey and ``add`` its check; False when it fails."""
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)

    def header(name: str) -> Any:
        return page.get_by_role("columnheader", name=name, exact=True)

    def sort() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        sidebar = page.get_by_role("navigation", name="Main")
        sidebar.get_by_role("link", name="Transactions", exact=True).click()
        page.get_by_role("heading", level=1, name="Transactions").wait_for()

        header("Payee").get_by_role("button").click()
        expect(header("Payee")).to_have_attribute("aria-sort", "ascending")

        # The first row's account, by the link its row shows.
        page.locator("tbody a[href*='/accounts/']").first.click()
        page.get_by_role("tab", name="All activity").wait_for()
        expect(header("Date")).to_have_attribute("aria-sort", "descending")
        balance = page.locator("tbody tr td:nth-last-child(2)").filter(has_text=re.compile(r"\d"))
        expect(balance).not_to_have_count(0)
        header("Amount").get_by_role("button").click()
        expect(header("Amount")).to_have_attribute("aria-sort", "descending")
        expect(balance).to_have_count(0)
        page.reload()
        expect(header("Amount")).to_have_attribute("aria-sort", "descending")
        header("Date").get_by_role("button").click()
        expect(balance).not_to_have_count(0)

    id_, what = "J11", "a click on a column header sorts the transactions"
    try:
        sort()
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
