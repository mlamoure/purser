"""Usability journeys for passwords, in a real browser (#1556).

``run_setup_drill.py`` runs these on every release. Each one is what a person
does, found the way a person finds it: it starts on Overview or on the sign-in
page and uses only visible links and labels, never a typed route, except the
address Purser shows with a one-time code. A feature nobody can find fails its
journey, however well its route works.

  J1  an administrator adds a member; the member opens the address shown,
      enters the code, chooses a password and is in
  J2  the member finds and changes their own password; the old one is refused
  J3  the administrator resets the member while the member's page is open:
      that page returns to sign-in without a click
  J4  the member's old password is refused, and the code sets a new one
  J5  a browser that is already signed in opens the address and sees the form
  J6  Change password is in the Settings menu, under Your account, and on the
      administrator's own row under Users

On their own, against a Purser that is set up already (it adds a member):

  uv run --group e2e python tests/e2e/password_journeys.py \\
      http://localhost:8000 admin@example.com ADMIN-PASSWORD
"""

from __future__ import annotations

import re
import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

CODE_RE = re.compile(r"\b[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){3}\b")
ADDRESS_RE = re.compile(r"https?://\S+/reset-password")
FIRST, SECOND, THIRD = (f"synthetic-member-password-{n}" for n in ("one", "two", "three"))

# (id, what, ok, detail): Report.add in run_setup_drill.py.
Add = Callable[[str, str, bool, str], object]


def _overview(page: Any) -> None:
    page.get_by_role("heading", level=1, name="Overview").wait_for()


def _sign_in(page: Any, email: str, password: str) -> None:
    page.get_by_role("heading", name="Sign in to Purser").wait_for()
    page.get_by_label("Email", exact=True).fill(email)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()


def _use_code(page: Any, email: str, code: str, password: str) -> None:
    page.get_by_role("heading", name="Set your password").wait_for()
    page.get_by_label("Email", exact=True).fill(email)
    page.get_by_label("One-time code", exact=True).fill(code)
    page.get_by_label("New password (8+ characters)").fill(password)
    page.get_by_label("New password again").fill(password)
    page.get_by_role("button", name="Set password", exact=True).click()
    _overview(page)


def _open_users(page: Any) -> None:
    """From Overview to Settings, Users, by the links on the page."""
    page.get_by_role("link", name="Overview", exact=True).first.click()
    _overview(page)
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Settings").click()
    page.get_by_role("navigation", name="Settings").get_by_role("link", name="Users").click()
    page.get_by_role("heading", name="Add a user").wait_for()


def _shown_code(page: Any, email: str) -> tuple[str, str]:
    """The code and the address the panel gives the administrator."""
    panel = page.get_by_role("status").filter(has_text=f"One-time code for {email}")
    panel.wait_for()
    text = panel.inner_text()
    code, address = CODE_RE.search(text), ADDRESS_RE.search(text)
    assert code and address, f"no code or no address in the panel: {text!r}"
    return code.group(0), address.group(0)


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    """Run the journeys in order (each goes on from the one before) and
    ``add`` a check for each. Stops at the first that fails; False then."""
    member_email = f"member-{uuid.uuid4().hex[:8]}@example.com"
    admin = browser.new_context().new_page()
    member = browser.new_context().new_page()
    pages = {"admin": admin, "member": member}
    said: list[str] = []
    for page in pages.values():
        page.set_default_timeout(20000)
        # The confirmation before a reset; J3 reads what it says.
        page.on("dialog", lambda dialog: (said.append(dialog.message), dialog.accept()))
    shown: dict[str, str] = {}

    def new_member() -> None:
        admin.goto(base)
        _sign_in(admin, admin_email, admin_password)
        _overview(admin)
        _open_users(admin)
        admin.get_by_label("Email", exact=True).fill(member_email)
        admin.get_by_role("button", name="Add user", exact=True).click()
        code, address = _shown_code(admin, member_email)
        member.goto(address)
        _use_code(member, member_email, code, FIRST)
        member.get_by_role("link", name=member_email).wait_for()

    def change_own_password() -> None:
        _overview(member)
        member.get_by_role("link", name=member_email).click()
        member.get_by_role("heading", level=1, name="Your account").wait_for()
        member.get_by_label("Current password", exact=True).fill(FIRST)
        member.get_by_label("New password", exact=True).fill(SECOND)
        member.get_by_label("New password again", exact=True).fill(SECOND)
        member.get_by_role("button", name="Change password", exact=True).click()
        member.get_by_text(re.compile(r"^Password changed\.")).wait_for()
        member.get_by_role("button", name="Log out").click()
        _sign_in(member, member_email, FIRST)
        member.get_by_text("invalid email or password").wait_for()
        _sign_in(member, member_email, SECOND)
        # The browser may still show the page it signed out from.
        member.get_by_role("link", name="Overview", exact=True).first.click()
        _overview(member)

    def reset_while_open() -> None:
        _open_users(admin)
        admin.get_by_role("button", name=f"More actions for {member_email}").click()
        admin.get_by_role("menuitem", name="Reset password…").click()
        shown["code"], shown["address"] = _shown_code(admin, member_email)
        assert said and "old password stops working" in said[-1], f"the confirmation said {said}"
        # Nobody touches the member's page.
        member.get_by_role("heading", name="Sign in to Purser").wait_for()

    def only_the_code_works() -> None:
        _sign_in(member, member_email, SECOND)
        member.get_by_text("invalid email or password").wait_for()
        member.get_by_role("link", name="Forgot your password?").click()
        _use_code(member, member_email, shown["code"], THIRD)

    def signed_in_browser_sees_the_form() -> None:
        admin.goto(shown["address"])
        admin.get_by_label("One-time code", exact=True).wait_for()
        admin.get_by_text(f"This browser is signed in as {admin_email}").wait_for()
        admin.get_by_role("link", name="Back to Purser").click()
        _overview(admin)

    def menu_and_own_row_lead_to_change_password() -> None:
        _open_users(admin)
        menu = admin.get_by_role("navigation", name="Settings")
        menu.get_by_role("link", name="Your account").click()
        admin.get_by_label("Current password", exact=True).wait_for()
        _open_users(admin)
        admin.get_by_role("button", name=f"More actions for {admin_email}").click()
        admin.get_by_role("menuitem", name="Change password…").click()
        admin.get_by_label("Current password", exact=True).wait_for()

    for id_, what, journey in (
        ("J1", "a new member chooses their password with the code and address shown", new_member),
        ("J2", "a member finds and changes their password from Overview", change_own_password),
        ("J3", "a reset sends the member's open page to sign-in by itself", reset_while_open),
        ("J4", "after a reset only the code gets the member in", only_the_code_works),
        (
            "J5",
            "the address opens the form in a signed-in browser",
            signed_in_browser_sees_the_form,
        ),
        (
            "J6",
            "the Settings menu and an administrator's own row lead to Change password",
            menu_and_own_row_lead_to_change_password,
        ),
    ):
        try:
            journey()
        except Exception as exc:
            for who, page in pages.items():
                page.screenshot(
                    path=str(Path(tempfile.gettempdir()) / f"purser-journey-{id_}-{who}.png")
                )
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
