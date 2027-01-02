"""The Spending journeys from Overview.

  J16  a category's bar opens its chart, with a refund month, and the period
       steps back and forward (#1834 A/B, #1832 A)
  J24  the tags are compared, one is opened and its transactions listed, and
       the page becomes that tag's report (#1728)

The setup drill runs this on a disposable instance with synthetic transactions.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

Add = Callable[[str, str, bool, str], object]


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    """Run both and ``add`` their checks; False when one fails."""
    who = (browser, base, admin_email, admin_password, add)
    return all([_by_category(*who), _by_tag(*who)])


def _sign_in(page: Any, base: str, admin_email: str, admin_password: str) -> None:
    page.set_default_timeout(20_000)
    page.goto(base)
    page.get_by_label("Email", exact=True).fill(admin_email)
    page.get_by_label("Password", exact=True).fill(admin_password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.get_by_role("heading", level=1, name="Overview").wait_for()


def _create(context: Any, base: str, path: str, data: dict[str, Any]) -> Any:
    response = context.request.post(base + path, data=data)
    assert response.status == 201, response.text()
    return response.json()


def _by_category(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import expect

    what = "an Overview category opens Spending, shows a refund month, and steps to it and back"
    with browser.new_context() as context:
        page = context.new_page()
        try:
            _sign_in(page, base, admin_email, admin_password)

            clock = context.request.get(base + "/clock")
            assert clock.ok, clock.status
            today = date.fromisoformat(clock.json()["ledger_today"])
            last_month = today.replace(day=1) - timedelta(days=1)
            tag = uuid.uuid4().hex[:8]
            name = f"Example Spending {tag}"
            account = f"assets.spending_{tag}"
            category = f"expenses.spending_{tag}"
            for path, data in (
                ("/accounts", {"name": name, "path": account, "type": "checking"}),
                ("/categories", {"name": name, "path": category, "type": "category_expense"}),
            ):
                _create(context, base, path, data)
            for day, amount in (
                (today, "-12345.67"),
                (last_month, "-20.00"),
                (last_month, "45.00"),
            ):
                _create(
                    context,
                    base,
                    "/transactions",
                    {
                        "account": account,
                        "category": category,
                        "date": day.isoformat(),
                        "amount": amount,
                        "status": "posted",
                    },
                )

            page.reload()
            card = page.get_by_role("region", name="Spending this month")
            card.get_by_role("link", name=f"{name}, $12,345.67. Open Spending").press("Enter")
            expect(page.get_by_role("heading", level=1, name="Spending")).to_be_visible()
            picker = page.get_by_role("combobox", name="Category shown in the chart")
            expect(picker.locator("option:checked")).to_have_text(name)
            chart = page.get_by_role("group", name=re.compile(rf"^{name} by month, "))
            refund = chart.get_by_role("button", name=re.compile(r": -\$25\.00$"))
            expense = chart.get_by_role("button", name=re.compile(r": \$12,345\.67$"))
            expect(refund).to_be_visible()
            negative = refund.locator("[data-testid^=bar-]").bounding_box()
            positive = expense.locator("[data-testid^=bar-]").bounding_box()
            assert negative and positive and negative["height"] > 0
            assert negative["y"] >= positive["y"] + positive["height"] - 1

            previous = page.get_by_role("button", name="Previous period")
            next_period = page.get_by_role("button", name="Next period")
            expect(next_period).to_be_disabled()
            previous.click()
            expect(refund).to_have_attribute("aria-current", "true")
            next_period.click()
            expect(expense).to_have_attribute("aria-current", "true")
            expect(next_period).to_be_disabled()
        except Exception as exc:
            add("J16", what, False, repr(exc)[:400])
            return False
    add("J16", what, True, "")
    return True


def _by_tag(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import expect

    what = "tags are compared, one is opened and listed, and Spending becomes its report"
    with browser.new_context() as context:
        page = context.new_page()
        try:
            _sign_in(page, base, admin_email, admin_password)
            clock = context.request.get(base + "/clock")
            mark = uuid.uuid4().hex[:8]
            tag, name = f"Example visit {mark}", f"Example travel {mark}"
            account, category = f"assets.trip_{mark}", f"expenses.trip_{mark}"
            for path, data in (
                ("/accounts", {"name": name, "path": account, "type": "checking"}),
                ("/categories", {"name": name, "path": category, "type": "category_expense"}),
                ("/tags", {"name": tag}),
            ):
                _create(context, base, path, data)
            for payee, amount, tags in (("Harbor Inn", "-61.25", [tag]), ("No trip", "-5.00", [])):
                _create(
                    context,
                    base,
                    "/transactions",
                    {
                        "account": account,
                        "category": category,
                        "date": clock.json()["ledger_today"],
                        "amount": amount,
                        "payee": payee,
                        "status": "posted",
                        "tags": tags,
                    },
                )

            spending = page.get_by_role("navigation", name="Main").get_by_role(
                "link", name="Spending", exact=True
            )
            spending.click()
            page.get_by_role("button", name="Tags", exact=True).click()
            expect(page.get_by_role("list", name="Spending by tag")).to_contain_text("No tag")
            page.get_by_role("button", name=tag).click()
            expect(page.get_by_role("list", name=f"{tag} categories")).to_contain_text("$61.25")
            page.get_by_role("link", name=f"View transactions for {tag}, {name}").click()
            expect(page.get_by_role("heading", level=1, name="Transactions")).to_be_visible()
            rows = page.get_by_role("region", name="Transactions")
            expect(rows).to_contain_text("Harbor Inn")
            expect(rows).not_to_contain_text("No trip")

            spending.click()
            # Transactions has a Tag menu too.
            expect(page.get_by_role("heading", level=1, name="Spending")).to_be_visible()
            page.get_by_role("combobox", name="Tag", exact=True).select_option(label=tag)
            total = page.get_by_role("region", name="Spending", exact=True)
            expect(total).to_contain_text("$61.25")
            expect(page.get_by_role("list", name="Spending by category")).to_contain_text(name)
        except Exception as exc:
            add("J24", what, False, repr(exc)[:400])
            return False
    add("J24", what, True, "")
    return True
