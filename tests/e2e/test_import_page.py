"""Opt-in browser test of the Import page (#820, #1127 review), one walk per
file type, against a NEW disposable instance (PURSER_E2E_URL, as
tests/e2e/test_onboarding.py; run_docker.py runs this file after that one).

It signs in as the onboarding test's admin, or sets up a pristine instance
itself with PURSER_E2E_SETUP_CODE. Each walk drops a synthetic file, decides
what the page asks, and checks that the number Review shows is what lands in the ledger and
what the result reports. Every name, date and amount is invented.
"""

import os
import re
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("PURSER_E2E_URL"), reason="requires isolated Docker E2E instance"
)

EMAIL = "onboarding@example.com"
PASSWORD = "synthetic-onboarding-password"
MEMBER = "import-member@example.com"


def _member(context: Any, admin: Any, url: str) -> None:
    """A member (read and write, no admin) signed in on ``context``."""
    users = admin.request.get(url + "/users").json()
    if not any(u["email"] == MEMBER for u in users):
        resp = admin.request.post(url + "/users", data={"email": MEMBER, "role": "member"})
        assert resp.ok, resp.text()
        body = {"email": MEMBER, "code": resp.json()["reset_code"], "new_password": PASSWORD}
        resp = context.request.post(url + "/auth/password/reset", data=body)
        assert resp.ok, resp.text()
    resp = context.request.post(url + "/auth/login", data={"email": MEMBER, "password": PASSWORD})
    assert resp.ok, resp.text()


def _sign_in(context: Any, url: str) -> None:
    status = context.request.get(url + "/auth/setup/status").json()
    if status == {"setup_needed": True}:
        body = {
            "email": EMAIL,
            "password": PASSWORD,
            "setup_code": os.environ["PURSER_E2E_SETUP_CODE"],
        }
        assert context.request.post(url + "/auth/setup", data=body).ok
    resp = context.request.post(url + "/auth/login", data={"email": EMAIL, "password": PASSWORD})
    assert resp.ok, resp.text()


def _review_count(page: Any) -> int:
    button = page.get_by_role("button", name=re.compile(r"^Import \d+ transactions?$"))
    return int(re.search(r"\d+", button.inner_text()).group(0))


def _ledger_ids(context: Any, url: str) -> set[str]:
    """The ID of every transaction the ledger lists: expected rows and void
    ones included, which the list leaves out by default."""
    ids: set[str] = set()
    while True:
        resp = context.request.get(
            url + "/transactions?status=pending&status=posted&status=expected&status=void",
            params={"limit": 200, "offset": len(ids), "include_voided": "true"},
        )
        assert resp.ok, resp.text()
        page = resp.json()
        ids |= {row["id"] for row in page["items"]}
        if not page["items"] or len(ids) >= page["total"]:
            return ids


def _import_and_check(page: Any, context: Any, url: str, expect: Any) -> None:
    """Review's number is what lands in the ledger, and what the result says.

    Each reviewed row is a new transaction. A row the import folds into one
    of them (a one-sided transfer it completes) leaves the list, and its ID
    resolves to the transaction that took it (decision 243), so nothing is
    lost or counted twice."""
    shown = _review_count(page)
    before = _ledger_ids(context, url)
    page.get_by_role("button", name=re.compile(r"^Import \d+ transactions?$")).click()
    expect(
        page.get_by_role(
            "heading", name=f"Imported {shown} new transaction{'' if shown == 1 else 's'}"
        )
    ).to_be_visible(timeout=120000)
    after = _ledger_ids(context, url)
    added = after - before
    assert len(added) == shown, (sorted(added), shown)
    for gone in before - after:
        resp = context.request.get(url + f"/transactions/{gone}")
        assert resp.ok, resp.text()
        assert resp.json()["id"] in added, (gone, resp.json()["id"], sorted(added))


def test_one_walk_per_file_type(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    from tests.import_page_fixtures import CSV, QIF
    from tests.test_quicken_investments import History

    url = os.environ["PURSER_E2E_URL"].rstrip("/")
    qif = tmp_path / "checking-2026.qif"
    qif.write_text(QIF, encoding="utf-8")
    csv = tmp_path / "activity.csv"
    csv.write_text(CSV, encoding="utf-8")
    (tmp_path / "quicken").mkdir()
    quicken = History(tmp_path / "quicken").path

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(30000)
        expect = playwright.expect
        try:
            _sign_in(context, url)

            # QIF: nothing to decide, so straight to Review.
            page.goto(url + "/import")
            page.set_input_files("input[type=file]", str(qif))
            expect(
                page.get_by_role("heading", name=re.compile(r"new transactions? from"))
            ).to_be_visible()
            # Its classes are tags (#1728): named here, then on the rows.
            expect(
                page.get_by_text("New tags: Beach trip on 2 transactions, Birthday on 1.")
            ).to_be_visible()
            _import_and_check(page, context, url, expect)
            page.goto(url + "/#/transactions?tag=Beach+trip")
            expect(page.get_by_text("Synthetic Cafe").first).to_be_visible()

            # CSV that names no account: the person names the new account.
            page.goto(url + "/import")
            page.set_input_files("input[type=file]", str(csv))
            page.get_by_role("combobox", name="Into Purser account for the file").select_option(
                "__named__"
            )
            page.get_by_role("textbox", name="Name of the new account for the file's rows").fill(
                "Example Bank"
            )
            page.get_by_role("button", name="Next: review").click()
            expect(page.get_by_text("New accounts: Example Bank.")).to_be_visible()
            _import_and_check(page, context, url, expect)

            # Quicken as a member (decision 204 (7)): an investment account
            # mapped to an existing brokerage account whose holdings Purser
            # tracks is imported, holdings and cash, and Review says so.
            resp = context.request.post(
                url + "/accounts",
                data={
                    "name": "Example Brokerage",
                    "type": "brokerage",
                    "path": "assets.example_brokerage",
                },
            )
            assert resp.ok, resp.text()
            resp = context.request.patch(
                url + f"/accounts/{resp.json()['id']}", data={"holdings_source": "manual"}
            )
            assert resp.ok, resp.text()
            member = browser.new_context()
            try:
                _member(member, context, url)
                mpage = member.new_page()
                mpage.set_default_timeout(30000)
                mpage.goto(url + "/import")
                mpage.set_input_files("input[type=file]", str(quicken))
                expect(mpage.get_by_role("heading", name="Investment accounts")).to_be_visible(
                    timeout=120000
                )
                mpage.get_by_role(
                    "combobox", name="Into Purser account for Brokerage One"
                ).select_option("assets.example_brokerage")
                mpage.get_by_role("button", name="Next: review").click()
                expect(
                    mpage.get_by_role("heading", name="Here is what the import will do")
                ).to_be_visible(timeout=120000)
                _import_and_check(mpage, member, url, expect)
            finally:
                member.close()

            # Quicken with investment accounts and a fund with no ticker.
            page.goto(url + "/import")
            page.set_input_files("input[type=file]", str(quicken))
            expect(page.get_by_role("heading", name="Investment accounts")).to_be_visible(
                timeout=120000
            )
            next_button = page.get_by_role("button", name="Next: review")
            expect(next_button).to_be_disabled()
            page.get_by_role("textbox", name="Symbol for EXAMPLE PLAN FUND").fill("EXPLAN")
            page.get_by_role("checkbox", name="I'll enter its prices").check()
            next_button.click()
            expect(
                page.get_by_role("heading", name="Here is what the import will do")
            ).to_be_visible(timeout=120000)
            _import_and_check(page, context, url, expect)
            expect(page.get_by_text("Checked against Quicken")).to_be_visible()
        finally:
            context.close()
            browser.close()
