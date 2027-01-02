"""Find the server update setting from Overview in a disposable installation."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

Add = Callable[[str, str, bool, str], object]


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import expect

    context = browser.new_context(viewport={"width": 1280, "height": 860})
    page = context.new_page()
    page.set_default_timeout(20_000)
    what = "Overview shows the server version and General saves the update switch"
    try:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()

        sidebar = page.get_by_role("navigation", name="Main")
        expect(sidebar.get_by_text(re.compile(r"^Purser \d{4}\.\d+\.\d+$"))).to_be_visible()
        sidebar.get_by_role("link", name="Settings", exact=True).click()
        page.get_by_role("navigation", name="Settings").get_by_role(
            "link", name="General", exact=True
        ).click()
        toggle = page.get_by_role("switch", name="Check GitHub for new versions")
        expect(toggle).to_be_checked()
        toggle.click()
        expect(toggle).not_to_be_checked()
        expect(sidebar.get_by_role("link", name=re.compile(r" available$"))).to_have_count(0)
        page.reload()
        expect(toggle).not_to_be_checked()
        toggle.click()
        expect(toggle).to_be_checked()
    except Exception as exc:
        add("UPD1", what, False, str(exc))
        return False
    finally:
        context.close()
    add("UPD1", what, True, "")
    return True
