"""Usability journeys for favorite accounts, in a real browser (#1580).

``run_setup_drill.py`` runs these on every release, after the password
journeys. They start on Overview and use only what is on screen, never a
typed route.

  J7  a person opens an account from the sidebar and clicks the star beside
      its name: it is first in its group, with its star, in the sidebar, on
      All accounts and on the Overview of a narrow window
  J8  the same star removes it, and the group is in the order it had

On their own, against a Purser with two accounts in one group:

  uv run --group e2e python tests/e2e/favorite_journeys.py \\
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
    """Run the journeys in order and ``add`` a check for each. Stops at the
    first that fails; False then."""
    from playwright.sync_api import expect

    page = browser.new_context().new_page()
    page.set_default_timeout(WAIT_MS)
    sidebar = page.get_by_role("navigation", name="Main")
    state: dict[str, Any] = {}

    def names(label: str) -> list[str]:
        """The accounts of a sidebar group as read out, without balances."""
        links = sidebar.get_by_role("list", name=label, exact=True).get_by_role("link")
        return [text.rsplit(", ", 1)[0] for text in links.all_text_contents()]

    def group_of_two() -> tuple[str, list[str]]:
        sidebar.get_by_role("link", name="All accounts").wait_for()
        sidebar.get_by_role("button", expanded=True).first.wait_for()
        for text in sidebar.get_by_role("button", expanded=True).all_text_contents():
            label = text.split(", ", 1)[0]
            group = sidebar.get_by_role("list", name=label, exact=True)
            # Investments with subgroups: each of those has its own order.
            if group.get_by_role("list").count() == 0 and len(names(label)) > 1:
                return label, names(label)
        raise AssertionError("no group in the sidebar has two accounts")

    def open_account(name: str) -> None:
        sidebar.get_by_role("link", name=name).click()
        page.get_by_role("heading", level=1, name=name).wait_for()

    def add_a_favorite() -> None:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        label, before = group_of_two()
        name = before[-1]
        state.update(label=label, before=before, name=name)
        open_account(name)
        page.get_by_role("button", name="Add to favorites").click()
        page.get_by_role("button", name="Remove from favorites").wait_for()
        first = sidebar.get_by_role("list", name=label, exact=True).get_by_role("link").first
        expect(first).to_have_text(re.compile(f"^Favorite, {re.escape(name)}, "), timeout=WAIT_MS)
        assert names(label) == [f"Favorite, {name}", *before[:-1]], names(label)

        sidebar.get_by_role("link", name="All accounts").click()
        page.get_by_role("heading", level=1, name="Accounts").wait_for()
        in_group = page.get_by_role("rowgroup", name=label, exact=True)
        expect(in_group.get_by_role("link").first).to_have_text(name, timeout=WAIT_MS)
        expect(in_group.get_by_text("Favorite,")).to_have_count(1)

        sidebar.get_by_role("link", name="Overview", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        wide = page.viewport_size
        page.set_viewport_size({"width": 390, "height": 844})
        expect(in_group.get_by_role("link").first).to_have_text(name, timeout=WAIT_MS)
        expect(in_group.get_by_text("Favorite,")).to_have_count(1)
        page.set_viewport_size(wide)

    def remove_it() -> None:
        open_account(state["name"])
        page.get_by_role("button", name="Remove from favorites").click()
        page.get_by_role("button", name="Add to favorites").wait_for()
        expect(sidebar.get_by_text("Favorite,")).to_have_count(0, timeout=WAIT_MS)
        assert names(state["label"]) == state["before"], names(state["label"])

    for id_, what, journey in (
        ("J7", "the star on an account's page puts it first in its group", add_a_favorite),
        ("J8", "the star removes it and the group is as it was", remove_it),
    ):
        try:
            journey()
        except Exception as exc:
            page.screenshot(path=str(Path(tempfile.gettempdir()) / f"purser-journey-{id_}.png"))
            add(id_, what, False, repr(exc)[:300])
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
