"""Usability journeys for tags, in a real browser (#1728).

``run_setup_drill.py`` runs them on every release, after the selection journey.
They start on Overview and use only what is on screen, never a typed route.

  J20  a person finds Tags in Settings and makes one, puts it on a
       transaction, and lists the transactions that have it
  J25  a person puts a tag on a scheduled transaction, sees it on the upcoming
       payment, and finds the rules that add tags

They delete the tags again, so the transaction is as it was, and end the
scheduled transaction J25 makes. On their own, against a Purser with at least
one transaction:

  uv run --group e2e python tests/e2e/tag_journeys.py \\
      http://localhost:8000 admin@example.com ADMIN-PASSWORD
"""

from __future__ import annotations

import re
import sys
import tempfile
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# (id, what, ok, detail): Report.add in run_setup_drill.py.
Add = Callable[[str, str, bool, str], object]
WAIT_MS = 20000
TAG = "Example trip"
BILL = "Zinnia Example Power"
BILL_TAG = "Example cabin"


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    """Run the journeys and ``add`` their checks; False when one fails."""
    made = run_transaction(browser, base, admin_email, admin_password, add)
    return run_schedule(browser, base, admin_email, admin_password, add) and made


def run_transaction(
    browser: Any, base: str, admin_email: str, admin_password: str, add: Add
) -> bool:
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)
    page.on("dialog", lambda dialog: dialog.accept())
    sidebar = page.get_by_role("navigation", name="Main")
    selection = page.get_by_role("group", name="Selection")
    counted = page.get_by_role("link", name=f"1 transaction with {TAG}")

    def open_tags() -> None:
        sidebar.get_by_role("link", name="Settings", exact=True).click()
        page.get_by_role("link", name=re.compile("^Tags")).first.click()
        page.get_by_role("heading", name="Your tags").wait_for()

    def use_a_tag() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()

        open_tags()
        page.get_by_role("button", name="New tag").click()
        form = page.get_by_role("form", name="New tag")
        form.get_by_label("Name").fill(TAG)
        form.get_by_role("button", name="Save").click()
        page.get_by_role("link", name=f"0 transactions with {TAG}").wait_for()

        sidebar.get_by_role("link", name="Transactions", exact=True).click()
        page.get_by_role("button", name="Select", exact=True).click()
        page.get_by_role("checkbox", name=re.compile("^Select (?!every row)")).first.check()
        selection.get_by_role("button", name="Tag…").click()
        picker = page.get_by_role("dialog", name="Tag the selected transactions")
        picker.get_by_role("checkbox", name=TAG).check()
        picker.get_by_role("button", name="Apply").click()
        selection.get_by_role("button", name="Done").click()

        page.get_by_role("list", name="Tags").get_by_role("link", name=TAG).first.click()
        expect(page.get_by_label("Tag", exact=True)).to_contain_text(TAG)
        expect(page.get_by_role("list", name="Tags")).to_have_count(1)

        open_tags()
        counted.wait_for()
        page.get_by_role("button", name=f"More actions for {TAG}").click()
        page.get_by_role("menuitem", name="Delete…").click()
        expect(counted).to_have_count(0)

    id_, what = "J20", "a tag is made, put on a transaction, and finds it"
    try:
        use_a_tag()
    except Exception as exc:
        page.screenshot(path=str(Path(tempfile.gettempdir()) / f"purser-journey-{id_}.png"))
        add(id_, what, False, f"{type(exc).__name__}: {str(exc)[:300]} (at {page.url})")
        return False
    add(id_, what, True, "")
    return True


def run_schedule(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)
    asked: list[str] = []

    def accept(dialog: Any) -> None:
        asked.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    sidebar = page.get_by_role("navigation", name="Main")
    what_it_is = page.get_by_role("region", name="What it is")
    bill = page.get_by_role("row").filter(has=page.get_by_role("button", name=BILL, exact=True))

    def choose(item: str) -> None:
        bill.get_by_role("button", name=f"More actions for {BILL}").click()
        page.get_by_role("menuitem", name=item).click()

    def tag_a_bill() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()

        sidebar.get_by_role("link", name="Bills & income", exact=True).click()
        page.get_by_role("button", name="New scheduled transaction").click()
        what_it_is.get_by_label("Payee").fill(BILL)
        what_it_is.get_by_label("Fixed amount").fill("-87.31")
        # Not due yet, so nothing is entered and the balances stay as they were.
        start = page.get_by_role("region", name="When it happens").get_by_label("Starts from")
        start.fill((date.today() + timedelta(days=7)).isoformat())
        page.get_by_role("button", name="Create", exact=True).click()

        choose("Edit…")
        what_it_is.get_by_role("combobox", name="Tags", exact=True).fill(BILL_TAG)
        page.get_by_role("option", name=f"Create “{BILL_TAG}”").click()
        page.get_by_role("button", name=f"Remove {BILL_TAG}").wait_for()
        page.get_by_role("button", name="Save", exact=True).click()
        expect(what_it_is).to_have_count(0)
        expect(bill.get_by_role("link", name=BILL_TAG)).to_be_visible()

        choose("Show occurrences")
        upcoming = page.get_by_role("row").filter(has_text="-$87.31").filter(has_not_text=BILL)
        expect(upcoming.last.get_by_role("link", name=BILL_TAG)).to_be_visible()

        sidebar.get_by_role("link", name="Settings", exact=True).click()
        page.get_by_role("link", name=re.compile("^Rules")).first.click()
        page.get_by_role("link", name=re.compile("^Rename & tag")).click()
        page.get_by_role("heading", name="Rename & tag").wait_for()

        page.get_by_role("link", name="Tags", exact=True).click()
        page.get_by_role("button", name=f"More actions for {BILL_TAG}").click()
        page.get_by_role("menuitem", name="Delete…").click()
        expect(page.get_by_role("link", name=f"0 transactions with {BILL_TAG}")).to_have_count(0)
        if asked != [f"Delete “{BILL_TAG}”? It comes off 1 scheduled transaction."]:
            raise AssertionError(f"Delete did not name the scheduled transaction: {asked}")

        sidebar.get_by_role("link", name="Bills & income", exact=True).click()
        bill.wait_for()
        expect(bill.get_by_role("link", name=BILL_TAG)).to_have_count(0)
        choose("End…")
        expect(bill).to_have_count(0)

    id_, what = "J25", "a tag on a scheduled transaction is on its upcoming payment"
    try:
        tag_a_bill()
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
