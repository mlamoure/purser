"""Usability journey for completing a payee, in a real browser (#1591).

``run_setup_drill.py`` runs it on every release, after the favorite account
journeys. It starts on Overview and uses only what is on screen, never a
typed route.

  J9  a person adds a transaction with a new payee; the next time they type
      its first letters it is listed, and they choose it with the keyboard

The category a payee brings comes from posted transactions only, and this one
waits for its bank row, so the web app's own tests cover that.

It leaves the one transaction it added. On its own, against a Purser with an
open account:

  uv run --group e2e python tests/e2e/payee_journeys.py \\
      http://localhost:8000 admin@example.com ADMIN-PASSWORD
"""

from __future__ import annotations

import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

# (id, what, ok, detail): Report.add in run_setup_drill.py.
Add = Callable[[str, str, bool, str], object]
WAIT_MS = 20000
PAYEE = "Zinnia Example Bakery"


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    """Run the journey and ``add`` its check; False when it fails."""
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)
    form = page.get_by_role("form", name="Add transaction")
    payee = form.get_by_role("combobox", name="Payee (optional)")
    category = form.get_by_label("Category or account")

    def open_form() -> None:
        page.get_by_role("button", name="Add transaction").click()
        account = page.get_by_label("Add to account")
        account.select_option(index=1)
        payee.wait_for()

    def complete_a_payee() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        sidebar = page.get_by_role("navigation", name="Main")
        sidebar.get_by_role("link", name="Transactions", exact=True).click()
        page.get_by_role("heading", level=1, name="Transactions").wait_for()

        open_form()
        payee.press_sequentially(PAYEE, delay=20)
        category.locator('option[value^="expenses."]').first.wait_for(state="attached")
        chosen = category.locator('option[value^="expenses."]').first.get_attribute("value")
        category.select_option(value=chosen)
        form.get_by_label("Amount").fill("4.25")
        form.get_by_role("button", name="Save").click()
        page.get_by_role("status").filter(has_text="Saved.").wait_for()

        open_form()
        payee.press_sequentially("zinn", delay=20)
        page.get_by_role("listbox", name="Payees").get_by_role("option", name=PAYEE).wait_for()
        payee.press("ArrowDown")
        payee.press("Enter")
        expect(payee).to_have_value(PAYEE)
        form.get_by_role("button", name="Cancel").click()

    def correct_a_payee() -> None:
        sidebar = page.get_by_role("navigation", name="Main")
        sidebar.get_by_role("link", name="Overview", exact=True).click()
        page.get_by_role("heading", name="Overview", exact=True).wait_for()
        sidebar.get_by_role("link", name="Settings", exact=True).click()
        page.get_by_role("link", name="Payees Correct a shared name", exact=False).click()
        page.get_by_label("Find a payee").fill("Zinnia Example")
        page.get_by_role("button", name="Search", exact=True).click()
        page.get_by_role("button", name=f"Edit display name for {PAYEE}").click()
        page.get_by_text("past and future transactions and schedules", exact=False).wait_for()
        corrected = "Zinnia Example Bakeshop"
        page.get_by_label("Display name", exact=True).fill(corrected)
        page.get_by_role("button", name="Save display name").click()
        page.get_by_role("button", name=f"Edit display name for {corrected}").click()
        page.get_by_role("button", name="Restore original name").click()
        page.get_by_role("button", name=f"Edit display name for {PAYEE}").wait_for()

    id_, what = "J9", "a payee typed once completes the next time"
    try:
        complete_a_payee()
    except Exception as exc:
        page.screenshot(path=str(Path(tempfile.gettempdir()) / f"purser-journey-{id_}.png"))
        add(id_, what, False, f"{type(exc).__name__}: {str(exc)[:300]} (at {page.url})")
        return False
    add(id_, what, True, "")
    id_, what = "J9b", "a shared display name can be corrected and restored"
    try:
        correct_a_payee()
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
