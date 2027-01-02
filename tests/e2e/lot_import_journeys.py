"""Import lots from Overview in a real browser (#1834, #1832).

The release setup drill runs this with a synthetic brokerage account and
two holdings created through the API. The browser previews two files.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from typing import Any

Add = Callable[[str, str, bool, str], object]


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import expect

    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(20000)
    try:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()

        tag = uuid.uuid4().hex[:8]
        account = f"Example Lot Imports {tag}"
        root = base.rstrip("/")
        created = page.request.post(
            f"{root}/accounts",
            data={
                "name": account,
                "path": f"assets.lot_imports_{tag}",
                "type": "brokerage",
                "tax_treatment": "taxable",
                "holdings_source": "manual",
            },
        )
        assert created.ok, f"could not create the test account: {created.status} {created.text()}"
        account_id = created.json()["id"]
        for symbol, quantity in (("LOTTESTA", "10"), ("LOTTESTB", "20")):
            position = page.request.post(
                f"{root}/accounts/{account_id}/positions",
                data={"symbol": symbol, "quantity": quantity},
            )
            assert position.ok, f"could not create {symbol}: {position.status} {position.text()}"

        main = page.get_by_role("navigation", name="Main")
        main.get_by_role("link", name="Investments", exact=True).click()
        page.get_by_role("tab", name="Tax", exact=True).click()
        page.get_by_role("button", name="What if I sell…", exact=True).click()
        estimate = page.get_by_role("dialog", name="What if I sell", exact=True)
        holding = estimate.get_by_role("button", name=f"LOTTESTB · {account}", exact=True)
        holding.locator("..").get_by_role("button", name="Import lots", exact=True).click()
        importing = page.get_by_role("dialog", name="Import lots", exact=True)
        file_input = importing.get_by_label("File", exact=True)
        file_input.set_input_files(
            {
                "name": "one-holding.csv",
                "mimeType": "text/csv",
                "buffer": b"Acquired,Shares,Total cost\n2025-01-02,20,200.00\n",
            }
        )
        expect(importing.get_by_label("Symbol", exact=True)).to_have_value("LOTTESTB")
        importing.get_by_role("button", name="Preview", exact=True).click()
        preview = importing.get_by_role("table", name="Preview", exact=True)
        expect(preview.get_by_role("rowheader", name="LOTTESTB", exact=True)).to_be_visible()

        file_input.set_input_files(
            {
                "name": "two-holdings.csv",
                "mimeType": "text/csv",
                "buffer": (
                    b"Symbol,Acquired,Shares,Total cost\n"
                    b"LOTTESTA,2025-01-02,1,10.00\n"
                    b"LOTTESTB,2025-01-02,2,20.00\n"
                ),
            }
        )
        for symbol, held in (("LOTTESTA", 10), ("LOTTESTB", 20)):
            header = preview.get_by_role("rowheader", name=symbol, exact=True)
            reason = re.compile(rf"Purser {held}(?:\.0+)?; record the sale or transfer out")
            expect(header).to_have_accessible_description(reason)
            expect(header.locator("xpath=../following-sibling::tr[1]")).to_contain_text(reason)
    except Exception as exc:
        add(
            "J15",
            "each holding shows its own symbol and lot refusal reasons",
            False,
            repr(exc)[:500],
        )
        return False
    finally:
        context.close()
    add("J15", "each holding shows its own symbol and lot refusal reasons", True, "")
    return True
