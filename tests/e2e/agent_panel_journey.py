"""Open a synthetic register row from Overview and review an agent's changes (#1844).

Run the release drill or call this module with the URL and an administrator's
credentials for a disposable instance with an open deposit account. Set
PURSER_AGENT_PANEL_CAPTURES to a directory to save the illustrated states.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

Add = Callable[[str, str, bool, str], object]
PAYEE = "Harbor Street Market"
SECOND_PAYEE = "Maple Street Bakery"
QUESTION = "Add a memo for this purchase."
FOLLOW_UP = "Update the memo to say what I bought."


def run(browser: Any, base: str, admin_email: str, admin_password: str, add: Add) -> bool:
    from playwright.sync_api import Error, expect

    context = browser.new_context(viewport={"width": 1600, "height": 1000})
    page = context.new_page()
    page.set_default_timeout(20_000)
    capture_path = os.environ.get("PURSER_AGENT_PANEL_CAPTURES")

    def capture(name: str) -> None:
        if capture_path:
            path = Path(capture_path)
            path.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(path / (name + ".png")), animations="disabled")

    def request(method: str, path: str, *, token: str | None = None, data: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {token}"} if token else {"Origin": base}
        try:
            result = page.request.fetch(base + path, method=method, headers=headers, data=data)
        except Error as exc:
            raise RuntimeError(
                f"Could not complete {method} {path}: {type(exc).__name__}"
            ) from None
        assert result.ok, f"{method} {path}: HTTP {result.status}"
        return result.json()

    what = "the agent panel opens from a register row and shows separate changes for two answers"
    try:
        page.goto(base)
        page.get_by_label("Email", exact=True).fill(admin_email)
        page.get_by_label("Password", exact=True).fill(admin_password)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", level=1, name="Overview").wait_for()

        account = next(
            row
            for row in request("GET", "/accounts")
            if row["type"] in {"checking", "savings", "cash"} and not row["closed_at"]
        )
        # Starter categories nest Groceries under Food. The demo ledger does not.
        groceries = next(
            row["path"]
            for row in request("GET", "/categories")
            if row["path"].startswith("expenses.") and row["path"].endswith(".groceries")
        )
        date = request("GET", "/clock")["ledger_today"]

        def purchase(payee: str) -> Any:
            return request(
                "POST",
                "/transactions",
                data={
                    "account": account["id"],
                    "category": groceries,
                    "amount": "-86.40" if payee == PAYEE else "-4.25",
                    "date": date,
                    "payee": payee,
                    "status": "pending",
                },
            )

        transaction = purchase(PAYEE)
        if capture_path:
            purchase(SECOND_PAYEE)
        agent = request(
            "POST", "/tokens", data={"name": "example-panel-agent", "scopes": ["read", "write"]}
        )["token"]
        request("GET", "/agent-requests", token=agent)
        summary = request("GET", "/agent-requests/summary")
        assert summary["agent"]["state"] == "connected", "The scripted agent did not connect."
        name = summary["agent"]["name"]
        page.reload()
        page.get_by_role("heading", level=1, name="Overview").wait_for()
        page.get_by_role("button", name=f"{name} connected", exact=True).wait_for()

        page.get_by_role("navigation", name="Main").get_by_role(
            "link", name="Transactions", exact=True
        ).click()
        page.get_by_role("heading", level=1, name="Transactions").wait_for()
        row_menu = page.get_by_role("button", name=f"More actions for {PAYEE}")
        row_menu.click()
        page.get_by_role("menuitem", name=f"Have {name} change this").click()
        panel = page.get_by_role("dialog", name=name, exact=True)
        message = panel.get_by_role("textbox")
        expect(message).to_be_focused()
        expect(panel.get_by_role("region", name="About")).to_contain_text(PAYEE)
        if capture_path:
            panel.get_by_role("button", name=f"Ask {name}", exact=True).click()
            panel.get_by_role("button", name="+ Add", exact=True).click()
            page.get_by_text(SECOND_PAYEE, exact=True).click()
            panel.get_by_role("list", name="Starting questions").wait_for()
            capture("starting")
            panel.get_by_role("button", name=re.compile(rf"^Remove .*{SECOND_PAYEE}")).click()
            panel.get_by_role("button", name=f"Have {name} change something", exact=True).click()
        message.fill(QUESTION)
        panel.get_by_role("button", name="Send", exact=True).click()
        expect(panel.get_by_text("Queued", exact=True)).to_be_visible()

        requests = request("GET", "/agent-requests?status=queued", token=agent)
        item = next(item for item in requests if item["last_text"] == QUESTION)
        route = f"/agent-requests/{item['id']}"
        claim = request("POST", route + "/claim", token=agent)["claim_id"]
        request(
            "POST",
            route + "/activity",
            token=agent,
            data={"claim_id": claim, "text": "Updating the purchase memo"},
        )
        memo = f"/transactions/{transaction['id']}/memo"
        request("PUT", memo, token=agent, data={"memo": "Groceries"})
        expect(panel.get_by_text("Updating the purchase memo · 1 changed so far")).to_be_visible()
        capture("working")
        panel.get_by_role("button", name="Close agent panel").click()
        expect(
            page.get_by_text(f"{name} is working on “{QUESTION}” · 1 changed so far")
        ).to_be_visible()
        capture("outside-working")

        request(
            "POST",
            route + "/answer",
            token=agent,
            data={
                "claim_id": claim,
                "text": "I added the memo.",
                "changes": [
                    {
                        "kind": "transaction",
                        "id": transaction["id"],
                        "note": "Added the purchase memo",
                    }
                ],
            },
        )
        expect(page.get_by_text(f"{name} finished “{QUESTION}” · changed 1")).to_be_visible()
        expect(page.get_by_text("I added the memo.", exact=True)).to_have_count(0)
        capture("outside-finished")
        page.get_by_role("button", name=f"{name} 1 new answer", exact=True).click()
        expect(panel.get_by_role("heading", name="Conversations")).to_be_visible()
        expect(panel.get_by_text("New answer", exact=True)).to_be_visible()
        capture("conversations")
        panel.get_by_role("button", name=re.compile(rf"{PAYEE}.*I added the memo")).click()

        first = panel.get_by_role("article", name="Agent answer").first
        expect(first.get_by_role("region", name="Changed 1 transaction")).to_be_visible()
        first.get_by_text("Details", exact=False).click()
        expect(first.get_by_text("Added the purchase memo", exact=True)).to_be_visible()
        expect(first.get_by_role("button", name="Transaction history")).to_be_visible()
        capture("details")
        first.get_by_text("Details", exact=False).click()

        message.fill(FOLLOW_UP)
        panel.get_by_role("button", name="Send", exact=True).click()
        expect(panel.get_by_text("Queued", exact=True)).to_be_visible()
        claim = request("POST", route + "/claim", token=agent)["claim_id"]
        request("PUT", memo, token=agent, data={"memo": "Tea and bread"})
        request(
            "POST",
            route + "/answer",
            token=agent,
            data={
                "claim_id": claim,
                "text": "I updated the memo to list what you bought.",
                "changes": [],
            },
        )
        answers = panel.get_by_role("article", name="Agent answer")
        expect(answers).to_have_count(2)
        expect(answers.first.locator("dd").get_by_text("Groceries", exact=True)).to_be_visible()
        expect(answers.first.get_by_text("Tea and bread", exact=True)).to_have_count(0)
        expect(answers.last.locator("dd").get_by_text("Tea and bread", exact=True)).to_be_visible()
        expect(answers.last.get_by_text("not reported", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Show", exact=True)).to_have_count(0)
        capture("desktop-conversation")

        page.set_viewport_size({"width": 390, "height": 844})
        expect(panel).to_have_attribute("aria-modal", "true")
        expect(answers.last.get_by_role("region", name="Changed 1 transaction")).to_be_visible()
        capture("phone-conversation")
        panel.get_by_role("button", name="New Conversation").click()
        panel.get_by_role("button", name="+ Add", exact=True).click()
        page.get_by_text(PAYEE, exact=True).first.click()
        expect(panel.get_by_role("textbox")).to_be_focused()
        expect(panel.get_by_role("region", name="About")).to_contain_text(PAYEE)
        capture("phone-starting")
    except Exception as exc:
        capture("failure")
        add("J18", what, False, f"{type(exc).__name__}: {str(exc)[:600]} (at {page.url})")
        return False
    finally:
        context.close()
    add("J18", what, True, "")
    return True


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    if len(sys.argv) != 4:
        sys.exit("Usage: agent_panel_journey.py URL ADMIN-EMAIL ADMIN-PASSWORD")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        result = run(
            browser, *sys.argv[1:], lambda id_, what, good, detail: print(id_, what, good, detail)
        )
    sys.exit(0 if result else 1)
