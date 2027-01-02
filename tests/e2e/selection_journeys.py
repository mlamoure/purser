"""Usability journey for adding up selected transactions, in a real browser
(#1590).

``run_setup_drill.py`` runs it on every release, after the payee journey. It
starts on Overview and uses only what is on screen, never a typed route.

  J10  a person ticks two transactions and reads their total, then Select All
       on the account's register, and Escape puts the page back

It changes nothing. On its own, against a Purser with an account that has at
least two transactions:

  uv run --group e2e python tests/e2e/selection_journeys.py \\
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
    line = page.get_by_role("group", name="Selection")
    ticks = page.get_by_role("checkbox", name=re.compile("^Select (?!every row)"))

    def add_up() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        sidebar = page.get_by_role("navigation", name="Main")
        sidebar.get_by_role("link", name="Transactions", exact=True).click()
        page.get_by_role("heading", level=1, name="Transactions").wait_for()

        page.get_by_role("button", name="Select", exact=True).click()
        ticks.nth(0).check()
        ticks.nth(1).check()
        expect(line).to_contain_text(re.compile(r"\b2 selected · -?\S*\d"))
        line.get_by_role("button", name="Done").click()
        expect(ticks).to_have_count(0)

        # The first row's account, by the link its row shows.
        page.locator("tbody a[href*='/accounts/']").first.click()
        page.get_by_role("tab", name="All activity").wait_for()
        # The tab precedes the account response. Its forecast range sets the
        # selection filters, so wait for the Today register before selecting.
        register = page.get_by_role("region", name="Account register")
        register.get_by_text("Today", exact=True).wait_for()
        page.get_by_role("button", name="Select", exact=True).click()
        line.get_by_role("button", name="Select All", exact=True).click()
        expect(line).to_contain_text(re.compile(r"All [\d,]+ selected · -?\S*\d"))
        page.keyboard.press("Escape")
        expect(line).to_have_count(0)

    id_, what = "J10", "selected transactions show their count and total"
    try:
        add_up()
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
