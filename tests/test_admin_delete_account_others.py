"""What ``purser admin delete-account`` leaves on the other accounts
(#1635, #1768).

A person maps two bank accounts, changes transactions and schedules through
the REST API, closes the duplicate and runs the command. Afterwards the
surviving account must read as its bank does: its balance summary counts what
its Not cleared view lists, a reconcile to the bank's own figure books
nothing, and the next sync brings nothing back twice. Synthetic data only.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from tests import test_feed
from tests.conftest import now, today
from tests.test_transfers import Harness, _epoch, two_account_payload

feed_env = test_feed.feed_env

D = Decimal
CHECKING, SAVINGS = "assets.checking", "assets.savings"
SPENDING, EARNING = "expenses.uncategorized", "income.uncategorized"


@pytest.fixture
def bank(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> "Bank":
    return Bank(client, monkeypatch)


class Bank:
    """Checking with a deposit and a payment, and an empty Savings."""

    def __init__(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self.client = client
        self.feed = Harness(client, monkeypatch)
        self.rows = [
            {"id": i, "amount": amount, "posted": _epoch(days), "description": label}
            for i, amount, days, label in (
                ("pay", "2500.00", 10, "EXAMPLE PAYROLL"),
                ("move", "-75.00", 8, "EXAMPLE MOVE"),
            )
        ]
        self.feed.use_payload(two_account_payload(self.rows, []))
        self.connection = self.feed.connect_and_map_both()
        self.feed.sync(self.connection)

    def post(self, amount: str, label: str) -> None:
        """The bank posts one more on checking today."""
        stamp = int(now().timestamp())
        self.rows.append({"id": label, "amount": amount, "posted": stamp, "description": label})
        self.feed.use_payload(two_account_payload(self.rows, []))
        assert self.feed.sync(self.connection)["imported"] == 1

    def account(self, path: str = CHECKING) -> dict[str, Any]:
        params = {"include_balances": True, "include_closed": True}
        listed = self.client.get("/accounts", params=params).json()
        (found,) = [a for a in listed if a["path"] == path]
        return dict(found)

    def register(self, **params: Any) -> list[dict[str, Any]]:
        params = {"account": CHECKING, "status": ["pending", "posted"], **params}
        return list(self.client.get("/transactions", params=params).json()["items"])

    def row(self, amount: str) -> dict[str, Any]:
        (found,) = [r for r in self.register() if D(r["amount"]) == D(amount)]
        return found

    def patch(self, row_id: str, **body: Any) -> dict[str, Any]:
        response = self.client.patch(f"/transactions/{row_id}", json=body)
        assert response.status_code == 200, response.text
        return dict(response.json())

    def split(self, row_id: str, into_savings: str) -> None:
        rest = D("2500.00") - D(into_savings)
        lines = [
            {"category": EARNING, "amount": str(rest)},
            {"category": f"[{SAVINGS}]", "amount": into_savings},
        ]
        response = self.client.put(f"/transactions/{row_id}/split", json={"lines": lines})
        assert response.status_code == 200, response.text

    def schedule(self, **body: Any) -> str:
        body = {"account": CHECKING, "rrule": _monthly(), **body}
        response = self.client.post("/schedules", json=body)
        assert response.status_code == 201, response.text
        return str(response.json()["id"])

    def delete_savings(self) -> tuple[str, str]:
        """Close it, read the preview, run it: both outputs."""
        response = self.client.post(
            f"/accounts/{self.account(SAVINGS)['id']}/close",
            json={"adjustment_category": "expenses.other"},
        )
        assert response.status_code == 200, response.text
        return _command(), _command("--yes")

    def reads_as_the_bank_does(self) -> None:
        amounts = sorted(D(row["amount"]) for row in self.rows)
        for _ in range(2):  # before and after the next sync
            account = self.account()
            assert D(account["balance"]) == sum(amounts)
            shown = self.client.get(f"/accounts/{account['id']}").json()
            summary = shown["bank_snapshot"]["comparison"]
            listed = self.register(status="unmatched")
            assert (summary["not_cleared_count"], listed) == (0, [])
            assert D(summary["not_cleared_total"]) == 0
            assert D(summary["cleared_balance"]) == sum(amounts)
            response = self.client.post(
                f"/accounts/{account['id']}/reconcile",
                json={
                    "as_of": today().isoformat(),
                    "statement_balance": str(sum(amounts)),
                    "dry_run": True,
                },
            )
            assert response.status_code == 200, response.text
            assert D(response.json()["adjustment"]) == 0
            assert sorted(D(r["amount"]) for r in self.register()) == amounts
            running = D(0)
            for row in reversed(self.register()):  # oldest first
                running += D(row["amount"])
                assert D(row["balance"]) == running
            assert self.feed.sync(self.connection)["imported"] == 0


def _command(*flags: str) -> str:
    from purser.cli import app

    result = CliRunner().invoke(app, ["admin", "delete-account", SAVINGS, *flags])
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def _monthly() -> str:
    """Monthly, next due some days from now."""
    return f"FREQ=MONTHLY;BYMONTHDAY={min((today() + timedelta(days=5)).day, 28)}"


def _line_of(engine: Engine, row_id: str) -> list[uuid.UUID]:
    """The correction line behind the row, newest first."""
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "WITH RECURSIVE line AS (SELECT id, reverses_id, 0 AS n FROM transactions"
                    " WHERE id = :id UNION ALL SELECT t.id, t.reverses_id, n + 1 FROM line"
                    " JOIN transactions t ON t.id = line.reverses_id)"
                    " SELECT id FROM line ORDER BY n"
                ),
                {"id": row_id},
            ).scalars()
        )


# ---------------------------------------------------------------------------
# #1635: corrected transactions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("edits", [["-500.00"], ["-500.00", "-501.00"]], ids=["once", "twice"])
def test_a_split_into_the_account(bank: Bank, migrated_engine: Engine, edits: list[str]) -> None:
    for into_savings in edits:
        bank.split(bank.row("2500.00")["id"], into_savings)
    preview, _ = bank.delete_savings()
    assert "before they became transfers with this account: 0" in preview
    bank.reads_as_the_bank_does()
    assert bank.row("2500.00")["category_path"] == EARNING
    # One line: the flat row corrects the bank's own, which keeps its content
    # hash, and nothing else of the two splits is left.
    with migrated_engine.connect() as conn:
        (current,) = conn.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                " WHERE p.amount = 2500 AND t.status = 'posted' AND t.reverses_id IS NOT NULL"
                " AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)"
            )
        ).scalars()
        line = _line_of(migrated_engine, str(current))
        assert len(line) == 3
        assert conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar() == 4


def test_a_bank_transaction_changed_into_a_transfer(bank: Bank) -> None:
    """The bank took the money out of checking: its transaction stays there,
    as it was before it became a transfer with the deleted account."""
    row = bank.row("-75.00")
    bank.patch(row["id"], category=f"[{SAVINGS}]")
    assert bank.row("-75.00")["category_path"] is None
    preview, _ = bank.delete_savings()
    assert "before they became transfers with this account: 1" in preview
    bank.reads_as_the_bank_does()
    assert bank.row("-75.00")["category_path"] == SPENDING


def test_one_moved_to_a_later_date_as_it_became_a_transfer(bank: Bank) -> None:
    """It goes back to its own date, before anything on the deleted account:
    the balances from that day on are worked out again."""
    row = bank.row("-75.00")
    edit = {"category": f"[{SAVINGS}]", "date": today().isoformat()}
    preview = bank.client.post(f"/transactions/{row['id']}/edit-preview", json=edit)
    assert preview.status_code == 200, preview.text
    applied = bank.client.post(
        f"/transactions/{row['id']}/edit-apply",
        json={
            **edit,
            "preview_token": preview.json()["preview_token"],
            "retry_key": str(uuid.uuid4()),
        },
    )
    assert applied.status_code == 200, applied.text
    assert bank.row("-75.00")["date"] == today().isoformat()
    bank.delete_savings()
    bank.reads_as_the_bank_does()
    assert bank.row("-75.00")["date"] == row["date"]


def test_its_payee_goes_back_too_and_its_memo_stays(bank: Bank) -> None:
    row = bank.row("-75.00")
    bank.patch(row["id"], category=f"[{SAVINGS}]")
    bank.patch(row["id"], payee="My Own Payee")
    bank.patch(row["id"], memo="For the trip")
    assert bank.row("-75.00")["payee"] == "My Own Payee"
    bank.delete_savings()
    bank.reads_as_the_bank_does()
    back = bank.row("-75.00")
    assert (back["payee"], back["memo"]) == (row["payee"], "For the trip")


def test_it_goes_back_to_the_category_it_had_last(bank: Bank) -> None:
    created = bank.client.post(
        "/categories",
        json={"name": "Fun", "type": "category_expense", "path": "expenses.fun"},
    )
    assert created.status_code == 201, created.text
    bank.patch(bank.row("-75.00")["id"], category="expenses.fun")
    bank.patch(bank.row("-75.00")["id"], category=f"[{SAVINGS}]")
    bank.delete_savings()
    bank.reads_as_the_bank_does()
    assert bank.row("-75.00")["category_path"] == "expenses.fun"


def _manual_transfer(bank: Bank) -> None:
    """A manual transaction of -25.00, changed into a transfer to savings."""
    response = bank.client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": SPENDING,
            "amount": "-25.00",
            "date": today().isoformat(),
            "payee": "Example Cafe",
            "status": "posted",
        },
    )
    assert response.status_code == 201, response.text
    bank.patch(response.json()["id"], category=f"[{SAVINGS}]")


def test_a_manual_transfer_the_bank_has_posted_since(bank: Bank) -> None:
    """The bank's row took the transfer's side on checking and comes back
    there: the manual transaction does not come back beside it."""
    _manual_transfer(bank)
    bank.post("-25.00", "EXAMPLE TRANSFER")
    assert len(bank.register()) == 3  # one transaction, not two
    preview, _ = bank.delete_savings()
    assert "before they became transfers with this account: 0" in preview
    bank.reads_as_the_bank_does()


@pytest.mark.parametrize("amount", ["-75.00", "2500.00"], ids=["payment", "deposit"])
def test_a_bank_transaction_changed_into_a_transfer_is_not_voided(bank: Bank, amount: str) -> None:
    """Deleting the account takes a voided transfer's line whole, and with it
    the import hash of a bank row at its start, so none may get there."""
    row = bank.row(amount)
    bank.patch(row["id"], category=f"[{SAVINGS}]")
    refused = bank.client.post(f"/transactions/{row['id']}/void", json={})
    assert refused.status_code == 422, refused.text
    assert "a transfer is not voided" in refused.json()["detail"]


def test_a_voided_transfer_stays_out(bank: Bank) -> None:
    """Deleting the account does not bring a voided transaction back."""
    _manual_transfer(bank)
    voided = bank.client.post(f"/transactions/{bank.row('-25.00')['id']}/void", json={})
    assert voided.status_code == 200, voided.text
    preview, _ = bank.delete_savings()
    assert "before they became transfers with this account: 0" in preview
    bank.reads_as_the_bank_does()


# ---------------------------------------------------------------------------
# #1768: schedules
# ---------------------------------------------------------------------------


def test_a_schedule_that_pays_into_the_account_goes_with_it(bank: Bank) -> None:
    bank.schedule(name="Monthly saving", counterparty_account=SAVINGS, amount="-50.00")
    kept = bank.schedule(name="Gym", category=SPENDING, amount="-20.00")
    assert len(bank.register(status="expected")) > 1
    preview, done = bank.delete_savings()
    assert "schedules to delete: 1\n" in preview
    assert f"Monthly saving: pays into this account from {CHECKING}\n" in preview
    assert "Gym" not in preview
    assert "1 schedules" in done
    assert [s["id"] for s in bank.client.get("/schedules").json()] == [kept]
    assert {D(r["amount"]) for r in bank.register(status="expected")} == {D("-20.00")}
    bank.reads_as_the_bank_does()


def test_a_schedule_that_pays_from_the_account_goes_with_it(bank: Bank) -> None:
    schedule = bank.schedule(
        name="Monthly return", account=SAVINGS, counterparty_account=CHECKING, amount="-50.00"
    )
    # Closing asks for that first.
    assert bank.client.post(f"/schedules/{schedule}/pause").status_code == 200
    preview, _ = bank.delete_savings()
    assert "schedules to delete: 1\n    Monthly return: pays from this account\n" in preview
    assert bank.client.get("/schedules").json() == []
    bank.reads_as_the_bank_does()


def test_a_schedule_with_a_split_line_to_the_account_stays(bank: Bank) -> None:
    schedule = bank.schedule(
        name="Pay",
        amount="900.00",
        lines=[
            {"category": EARNING, "amount": "1000.00"},
            {"category": f"[{SAVINGS}]", "amount": "-100.00"},
        ],
    )
    preview, _ = bank.delete_savings()
    assert "schedules to delete: 0\n" in preview
    assert "a split line that loses its account: 1\n    Pay\n" in preview
    (kept,) = bank.client.get("/schedules").json()
    assert kept["id"] == schedule
    bank.reads_as_the_bank_does()


def test_payments_from_before_the_schedule_paid_into_the_account_stay(bank: Bank) -> None:
    """The schedule had a category when the bank's payment settled it, and was
    pointed at the account later. That payment is checking's own."""
    schedule = bank.schedule(
        name="Saving",
        category=SPENDING,
        amount="-20.00",
        rrule=f"FREQ=MONTHLY;BYMONTHDAY={today().day}",
        dtstart=today().isoformat(),
    )
    bank.post("-20.00", "EXAMPLE SAVING")
    paid = bank.row("-20.00")
    assert (paid["status"], paid["description"]) == ("posted", "EXAMPLE SAVING")
    changed = bank.client.patch(f"/schedules/{schedule}", json={"counterparty_account": SAVINGS})
    assert changed.status_code == 200, changed.text
    bank.delete_savings()
    assert bank.client.get("/schedules").json() == []
    bank.reads_as_the_bank_does()


def _next_payment(bank: Bank, **change: Any) -> str:
    """The schedule's next payment, given a category of its own."""
    row = min(bank.register(status="expected"), key=lambda r: str(r["date"]))
    bank.patch(row["id"], category=SPENDING, account=CHECKING)
    if change:
        bank.patch(row["id"], **change)
    return str(row["date"])


def test_a_planned_payment_given_a_category_goes_with_its_schedule(bank: Bank) -> None:
    """It no longer touches the deleted account, and ending the schedule would
    take it away."""
    bank.schedule(name="Monthly saving", counterparty_account=SAVINGS, amount="-50.00")
    planned = len(bank.register(status="expected"))
    _next_payment(bank)  # closing savings skips the others
    preview, done = bank.delete_savings()
    assert (
        f"transactions to delete: {planned}\n    by status: expected=1, void={planned - 1}\n"
        in preview
    )
    assert "planned payments" not in preview
    assert f": {planned} transactions," in done
    assert bank.register(status="expected") == []
    bank.reads_as_the_bank_does()


def test_a_planned_payment_a_person_set_the_amount_of_stays(bank: Bank) -> None:
    """Ending the schedule leaves that one too: it is the person's own."""
    bank.schedule(name="Monthly saving", counterparty_account=SAVINGS, amount="-50.00")
    _next_payment(bank, amount="-60.00")
    preview, _ = bank.delete_savings()
    assert "planned payments you changed yourself that stay on other accounts: 1\n" in preview
    (kept,) = bank.register(status="expected")
    assert D(kept["amount"]) == D("-60.00")
    voided = bank.client.post(f"/transactions/{kept['id']}/void", json={})
    assert voided.status_code == 200, voided.text
    bank.reads_as_the_bank_does()


# ---------------------------------------------------------------------------
# Rules that name the account
# ---------------------------------------------------------------------------


def _rule(bank: Bank, state: str, **body: Any) -> str:
    created = bank.client.post("/rules", json=body)
    assert created.status_code == 201, created.text
    rule = str(created.json()["id"])
    if state == "active":
        confirm = {"confirm_links": 0} if body["type"] == "transfer_link" else {}
        activated = bank.client.post(f"/rules/{rule}/state", json={"state": state, **confirm})
        assert activated.status_code == 200, activated.text
    if state == "archived":
        assert bank.client.delete(f"/rules/{rule}").status_code == 200
    (stored,) = [r for r in _rules(bank) if r["id"] == rule]
    assert stored["state"] == state
    return rule


def _rules(bank: Bank) -> list[dict[str, Any]]:
    states = ("draft", "active", "disabled", "archived")
    found = [bank.client.get("/rules", params={"state": state}).json() for state in states]
    return [rule for listed in found for rule in listed]


@pytest.mark.parametrize("state", ["draft", "active", "archived"])
@pytest.mark.parametrize("names_it_as", ["first side", "second side", "category"])
def test_a_rule_that_names_the_account_goes_with_it(
    bank: Bank, names_it_as: str, state: str
) -> None:
    checking, savings = bank.account()["id"], bank.account(SAVINGS)["id"]
    payee = {"match_field": "payee", "match_mode": "equals", "match_text": "Example Nobody"}
    if names_it_as == "category":
        _rule(bank, state, type="categorize", category_id=savings, **payee)
        words = "Example Nobody → [sav-1]"
    else:
        pair = (savings, checking) if names_it_as == "first side" else (checking, savings)
        _rule(bank, state, type="transfer_link", pair_account_a=pair[0], pair_account_b=pair[1])
        words = "Link transfers between "
    filters = _rule(
        bank, "active", type="categorize", category_id=_spending(bank), account_ids=[savings]
    )
    preview, done = bank.delete_savings()
    assert f"rules to delete: 1\n    {words}" in preview
    assert f"({state})\n" in preview
    assert "1 rules" in done
    assert [r["id"] for r in _rules(bank)] == [filters]
    bank.reads_as_the_bank_does()


def _spending(bank: Bank) -> str:
    (found,) = [
        a["id"]
        for a in bank.client.get("/accounts", params={"include_virtual": True}).json()
        if a["path"] == SPENDING
    ]
    return str(found)


def test_a_transaction_a_rule_changed_into_a_transfer(bank: Bank) -> None:
    # A rule waits for the bank's own row on an account with a feed, so
    # savings has none: closing it unmaps it.
    for step in ("close", "reopen"):
        done = bank.client.post(f"/accounts/{bank.account(SAVINGS)['id']}/{step}", json={})
        assert done.status_code == 200, done.text
    _rule(
        bank,
        "active",
        type="categorize",
        category_id=bank.account(SAVINGS)["id"],
        match_field="payee",
        match_mode="equals",
        match_text="TRANSFER TO SAVINGS",
    )
    bank.post("-30.00", "TRANSFER TO SAVINGS")  # the sync applies it
    moved = bank.row("-30.00")
    assert moved["is_transfer"]
    bank.delete_savings()
    bank.reads_as_the_bank_does()
    assert bank.row("-30.00")["category_path"] == SPENDING
    # Its history still reads, though the rule it names is gone.
    history = bank.client.get(f"/transactions/{moved['id']}/history")
    assert history.status_code == 200, history.text
