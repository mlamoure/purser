"""Open the register from Overview and change its forecast in a real browser."""

from collections.abc import Callable
from datetime import date as Day
from datetime import timedelta
from typing import Any
from uuid import uuid4

Add = Callable[[str, str, bool, str], object]


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import expect

    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(20000)
    label = "the register opens at Today and shares the chart's forecast range"

    def post(path: str, data: dict[str, Any]) -> dict[str, Any]:
        response = page.request.post(base.rstrip("/") + path, data=data)
        assert response.ok, f"{path} answered {response.status}: {response.text()}"
        return dict(response.json())

    try:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", name="Overview", level=1).wait_for()

        tag = uuid4().hex[:8]
        name = f"Example Register {tag}"
        account = post(
            "/accounts",
            {
                "name": name,
                "path": f"assets.register_{tag}",
                "type": "checking",
            },
        )["id"]
        category = post(
            "/categories",
            {
                "name": f"Example Purchases {tag}",
                "path": f"expenses.register_{tag}",
                "type": "category_expense",
            },
        )["id"]
        today = Day.fromisoformat(
            page.request.get(base.rstrip("/") + "/clock").json()["ledger_today"]
        )
        for payee, days, amount, row_status in (
            ("Recorded purchase", -4, "-30.00", "posted"),
            ("Planned purchase", 4, "-20.00", "expected"),
        ):
            post(
                "/transactions",
                {
                    "account": account,
                    "category": category,
                    "payee": payee,
                    "date": (today + timedelta(days=days)).isoformat(),
                    "amount": amount,
                    "status": row_status,
                },
            )

        page.reload()
        page.get_by_role("heading", name="Overview", level=1).wait_for()
        page.get_by_role("link", name="All accounts", exact=True).click()
        page.get_by_role("link", name=name, exact=True).click()
        register = page.get_by_role("region", name="Account register")
        planned = register.get_by_role("row").filter(has_text="Planned purchase")
        expect(register.get_by_text("Today", exact=True)).to_be_visible()
        expect(planned.get_by_text("Projected", exact=True)).to_be_visible()
        expect(register.get_by_text("Recorded purchase", exact=True)).to_be_visible()

        forecast = page.get_by_role("group", name="Forecast", exact=True)
        expect(forecast.get_by_role("button", name="30d", exact=True)).to_have_attribute(
            "aria-pressed",
            "true",
        )
        forecast.get_by_role("button", name="Off", exact=True).click()
        expect(planned).to_have_count(0)
        expect(register.get_by_text("Recorded purchase", exact=True)).to_be_visible()
        page.get_by_role("tab", name="Upcoming", exact=True).click()
        expect(page.get_by_role("row").filter(has_text="Planned purchase")).to_be_visible()
        expect(page.get_by_text("Projected", exact=True)).to_have_count(0)

        # A new transfer on two manual accounts is quiet in the register.
        # Its confirmation states are still available from the row menu.
        other_name = f"Example Savings {tag}"
        destination = post(
            "/accounts",
            {"name": other_name, "path": f"assets.savings_{tag}", "type": "savings"},
        )["id"]
        post(
            "/transactions/transfer",
            {
                "from_account": account,
                "to_account": destination,
                "date": today.isoformat(),
                "amount": "20.00",
                "status": "posted",
                "payee": "Example savings transfer",
            },
        )
        page.get_by_role("tab", name="All activity", exact=True).click()
        page.reload()
        expect(page.get_by_role("tab", name="All activity", exact=True)).to_have_attribute(
            "aria-selected", "true"
        )
        register.get_by_role("button", name="More actions for Example savings transfer").click()
        page.get_by_role("menuitem", name="Transfer details…").click()
        details = register.get_by_role("region", name="Transfer clearing")
        expect(details.get_by_text("All tracked transfers confirmed")).to_be_visible()
        expect(details.get_by_text("Not tracked · no bank connection")).to_have_count(2)

        page.get_by_role("button", name="Account options", exact=True).click()
        page.get_by_role("menuitem", name="Account settings…").click()
        settings = page.get_by_role("navigation", name="Account settings sections")
        expect(settings.get_by_role("button", name="General")).to_have_attribute(
            "aria-pressed", "true"
        )
        settings.get_by_role("button", name="Bank feed").click()
        expect(page.get_by_role("heading", name="Connection", exact=True)).to_be_visible()
        page.get_by_role("button", name="Connect to a bank", exact=True).click()
        expect(page.get_by_label(f"Bank account for {name}")).to_be_visible()
        page.get_by_role("button", name="Cancel", exact=True).click()
        settings.get_by_role("button", name="Transfers").click()
        setting = page.get_by_label("Tell me if a transfer hasn't arrived after")
        expect(setting).to_have_value("0")
        setting.select_option("3")
        page.get_by_role("button", name="Save", exact=True).click()
        expect(setting).to_have_count(0)
        post(
            "/transactions/transfer",
            {
                "from_account": account,
                "to_account": destination,
                "date": (today - timedelta(days=3)).isoformat(),
                "amount": "25.00",
                # Only open pending transfers can predate the installation's
                # reminder cutoff. Older posted transfers are history.
                "status": "pending",
            },
        )
        page.get_by_role("navigation", name="Main").get_by_role(
            "link", name="Needs attention"
        ).click()
        page.get_by_role("heading", name="Needs attention", level=1).wait_for()
        headline = f"Did $25.00 leave {name}?"
        transfer_alert = page.get_by_role("article", name=headline, exact=True)
        expect(transfer_alert.get_by_role("link", name=headline, exact=True)).to_be_visible()
        transfer_alert.get_by_role("button", name="Mark cleared", exact=True).click()
        expect(transfer_alert).to_have_count(0)
    except Exception as exc:
        add("J17", label, False, repr(exc)[:500])
        return False
    finally:
        context.close()
    add("J17", label, True, "")
    return True
