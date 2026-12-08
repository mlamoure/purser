"""A hand-made transfer no bank row backs is edited from either account
(issue #1186 E, DESIGN §3.3 and §4, decision 230).

Both legs move together whichever register the edit comes from: an expected
or a pending transfer in place (`PATCH /transactions/{id}` with `account`
naming the side), a posted one through the reviewed correction
(`POST /transactions/{id}/edit-preview`, then `/edit-apply`: a reversal and a
replacement transfer between the same two accounts). A transfer with a bank
row behind either side keeps its own rules. `transfer_editable` tells a
client which rows these are.

Synthetic data only.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text

import purser.db
from purser.models import AuditLog
from tests.conftest import today
from tests.test_matching import _imported

D = Decimal
CHECKING, SAVINGS, CARD = "assets.checking", "assets.savings", "liabilities.card"
DINING = "expenses.dining"


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Rewards Card", "credit_card", CARD),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    resp = admin_client.post(
        "/categories", json={"name": "Dining", "type": "category_expense", "path": DINING}
    )
    assert resp.status_code == 201, resp.text


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _transfer(
    client: TestClient,
    amount: str,
    status: str,
    *,
    to: str = SAVINGS,
    days_ago: int = 3,
    headers: dict[str, str] | None = None,
) -> str:
    """A transfer typed by hand, Everyday to ``to``; its id."""
    made = _ok(
        client.post(
            "/transactions/transfer",
            headers=headers or {},
            json={
                "from_account": CHECKING,
                "to_account": to,
                "amount": amount,
                "date": (today() - timedelta(days=days_ago)).isoformat(),
                "description": "Monthly saving",
                "status": status,
            },
        )
    )
    return str(made["id"])


def _legs(client: TestClient, tx_id: str) -> dict[str, Decimal]:
    detail = _ok(client.get(f"/transactions/{tx_id}"))
    return {p["account_path"]: D(p["amount"]) for p in detail["postings"]}


def _row(client: TestClient, account: str, tx_id: str, statuses: list[str]) -> dict[str, Any]:
    page = _ok(
        client.get("/transactions", params={"account": account, "status": statuses, "limit": 200})
    )
    (row,) = [r for r in page["items"] if r["id"] == tx_id]
    return dict(row)


def _preview(client: TestClient, tx_id: str, body: dict[str, Any]) -> dict[str, Any]:
    return dict(_ok(client.post(f"/transactions/{tx_id}/edit-preview", json=body)))


def _apply(client: TestClient, tx_id: str, body: dict[str, Any], seen: dict[str, Any]) -> Any:
    return client.post(
        f"/transactions/{tx_id}/edit-apply",
        json={**body, "preview_token": seen["preview_token"], "retry_key": str(uuid.uuid4())},
    )


def _absorbed(client: TestClient, engine: Engine, transfer: str, status: str = "posted") -> str:
    """The card's own bank row (``status``, as the feed lists it), joined to
    the card side of ``transfer``."""
    from purser import ledger, transfers
    from purser.models import Account

    row = _imported(
        client, engine, CARD, "250.00", today() - timedelta(days=2), "THANK YOU", status
    )
    with purser.db.get_sessionmaker().begin() as session:
        card = session.execute(select(Account).where(Account.path == CARD)).scalar_one()
        transfers._absorb_row(
            session,
            row=ledger.get_transaction(session, uuid.UUID(row)),
            transfer=ledger.get_transaction(session, uuid.UUID(transfer)),
            account_id=card.id,
            amount=D("250.00"),
            signal="amount",
            actor_token_id=None,
        )
    return row


@pytest.mark.usefixtures("seeded")
class TestInPlace:
    """Expected and pending: `PATCH` with `account` naming the side."""

    @pytest.mark.parametrize("status", ["expected", "pending"])
    @pytest.mark.parametrize(
        ("side", "amount"), [(CHECKING, "-125.00"), (SAVINGS, "125.00")], ids=["from", "to"]
    )
    def test_an_amount_from_either_side_moves_both_legs(
        self, client: TestClient, status: str, side: str, amount: str
    ) -> None:
        transfer = _transfer(client, "100.00", status)
        edited = _ok(
            client.patch(f"/transactions/{transfer}", json={"amount": amount, "account": side})
        )
        assert edited["id"] == transfer and edited["status"] == status
        assert _legs(client, transfer) == {CHECKING: D("-125.00"), SAVINGS: D("125.00")}

    @pytest.mark.parametrize("side", [CHECKING, SAVINGS])
    def test_a_pending_transfer_takes_a_date_and_a_description_from_either_side(
        self, client: TestClient, migrated_engine: Engine, side: str
    ) -> None:
        transfer = _transfer(client, "100.00", "pending")
        moved = (today() - timedelta(days=1)).isoformat()
        edited = _ok(
            client.patch(
                f"/transactions/{transfer}",
                json={
                    "date": moved,
                    "description": "Holiday fund",
                    "payee": "Reserve",
                    "account": side,
                },
            )
        )
        assert edited["id"] == transfer
        assert (edited["date"], edited["description"], edited["payee"]) == (
            moved,
            "Holiday fund",
            "Reserve",
        )
        # One row, seen from both registers, with the same date and words.
        for account in (CHECKING, SAVINGS):
            row = _row(client, account, transfer, ["pending"])
            assert (row["date"], row["description"]) == (moved, "Holiday fund")
        assert _legs(client, transfer) == {CHECKING: D("-100.00"), SAVINGS: D("100.00")}
        with purser.db.get_sessionmaker()() as session:
            actions = session.scalars(
                select(AuditLog.action).where(AuditLog.entity_id == uuid.UUID(transfer))
            ).all()
        assert "transaction.update" in actions

    def test_the_direction_is_fixed(self, client: TestClient) -> None:
        transfer = _transfer(client, "100.00", "pending")
        resp = client.patch(
            f"/transactions/{transfer}", json={"amount": "125.00", "account": CHECKING}
        )
        assert resp.status_code == 422 and "reverse this transfer" in resp.text


@pytest.mark.usefixtures("seeded")
class TestPosted:
    """Posted: the reviewed correction, a reversal and a replacement."""

    @pytest.mark.parametrize(
        ("side", "amount"), [(CHECKING, "-125.00"), (SAVINGS, "125.00")], ids=["from", "to"]
    )
    def test_preview_and_apply_correct_both_legs_from_either_side(
        self, client: TestClient, migrated_engine: Engine, side: str, amount: str
    ) -> None:
        transfer = _transfer(client, "100.00", "posted")
        moved = (today() - timedelta(days=1)).isoformat()
        body = {
            "account": side,
            "amount": amount,
            "date": moved,
            "payee": "Reserve",
            "description": "Holiday fund",
        }
        seen = _preview(client, transfer, body)
        # The preview names the entry, removes nothing and shows both
        # accounts' change.
        assert [e["transaction_id"] for e in seen["affected"]] == [transfer]
        assert seen["remove_matches"] == []
        assert {d["account"]: D(d["amount"]) for d in seen["deltas"]} == {
            CHECKING: D("-25.00"),
            SAVINGS: D("25.00"),
        }
        # A preview writes nothing.
        assert _legs(client, transfer) == {CHECKING: D("-100.00"), SAVINGS: D("100.00")}

        result = _ok(_apply(client, transfer, body, seen))
        head = result["transaction_id"]
        assert head != transfer
        detail = _ok(client.get(f"/transactions/{head}"))
        assert detail["is_transfer"] is True and detail["status"] == "posted"
        assert (detail["date"], detail["payee"], detail["description"]) == (
            moved,
            "Reserve",
            "Holiday fund",
        )
        assert _legs(client, head) == {CHECKING: D("-125.00"), SAVINGS: D("125.00")}
        # Reversal and replacement: the original stays posted and corrected.
        with migrated_engine.connect() as conn:
            chain = conn.execute(
                text(
                    "SELECT r.reverses_id, h.reverses_id = r.id FROM transactions h "
                    "JOIN transactions r ON r.id = h.reverses_id WHERE h.id = :h"
                ),
                {"h": head},
            ).one()
        assert str(chain[0]) == transfer and chain[1] is True
        # Each register shows the one corrected row.
        for account, leg in ((CHECKING, "-125.00"), (SAVINGS, "125.00")):
            page = _ok(client.get("/transactions", params={"account": account, "limit": 200}))
            assert [(r["id"], D(r["amount"])) for r in page["items"]] == [(head, D(leg))]
            assert page["items"][0]["transfer_editable"] is True
        with purser.db.get_sessionmaker()() as session:
            actions = set(
                session.scalars(
                    select(AuditLog.action).where(AuditLog.entity_id == uuid.UUID(transfer))
                )
            )
        assert {"transaction.historical_correction", "transaction.historical_edit"} <= actions
        # The receipt takes it back.
        undone = _ok(client.post(f"/transactions/edits/{result['edit_id']}/undo"))
        assert _legs(client, undone["transaction_id"]) == {
            CHECKING: D("-100.00"),
            SAVINGS: D("100.00"),
        }

    def test_a_corrected_transfer_is_corrected_again(self, client: TestClient) -> None:
        transfer = _transfer(client, "100.00", "posted")
        first = {"account": CHECKING, "amount": "-110.00"}
        head = _ok(_apply(client, transfer, first, _preview(client, transfer, first)))[
            "transaction_id"
        ]
        second = {"account": SAVINGS, "amount": "120.00"}
        head = _ok(_apply(client, head, second, _preview(client, head, second)))["transaction_id"]
        assert _legs(client, head) == {CHECKING: D("-120.00"), SAVINGS: D("120.00")}
        assert _ok(client.get(f"/transactions/{head}"))["transfer_editable"] is True

    def test_an_amount_names_its_side(self, client: TestClient) -> None:
        transfer = _transfer(client, "100.00", "posted")
        resp = client.post(f"/transactions/{transfer}/edit-preview", json={"amount": "-125.00"})
        assert resp.status_code == 422 and "name the side" in resp.text

    def test_the_preview_shows_an_amount_that_turns_the_transfer_around(
        self, client: TestClient
    ) -> None:
        """The reviewed correction takes the sign as given (the in-place
        edit refuses it): the preview's account changes say what it does."""
        transfer = _transfer(client, "100.00", "posted")
        seen = _preview(client, transfer, {"account": CHECKING, "amount": "125.00"})
        assert {d["account"]: D(d["amount"]) for d in seen["deltas"]} == {
            CHECKING: D("225.00"),
            SAVINGS: D("-225.00"),
        }
        assert _legs(client, transfer) == {CHECKING: D("-100.00"), SAVINGS: D("100.00")}

    @pytest.mark.parametrize("field", ["amount", "date"])
    def test_the_plain_edit_names_preview_and_apply(self, client: TestClient, field: str) -> None:
        transfer = _transfer(client, "100.00", "posted")
        change = {
            "amount": {"amount": "-125.00", "account": CHECKING},
            "date": {"date": (today() - timedelta(days=1)).isoformat()},
        }[field]
        resp = client.patch(f"/transactions/{transfer}", json=change)
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert f"/transactions/{transfer}/edit-preview" in detail and "edit-apply" in detail
        assert "category" not in detail
        assert _legs(client, transfer) == {CHECKING: D("-100.00"), SAVINGS: D("100.00")}

    def test_a_label_edit_stays_one_request(self, client: TestClient) -> None:
        transfer = _transfer(client, "100.00", "posted")
        edited = _ok(client.patch(f"/transactions/{transfer}", json={"description": "Holiday"}))
        assert edited["id"] != transfer and edited["description"] == "Holiday"
        assert _legs(client, edited["id"]) == {CHECKING: D("-100.00"), SAVINGS: D("100.00")}


@pytest.mark.usefixtures("seeded")
class TestBankBacked:
    """A bank row behind either side: today's rules, unchanged."""

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_an_absorbed_bank_row_keeps_the_unlink_rule(
        self, client: TestClient, migrated_engine: Engine, status: str
    ) -> None:
        transfer = _transfer(client, "250.00", status, to=CARD)
        _absorbed(client, migrated_engine, transfer, status)
        row = _row(client, CARD, transfer, [status])
        assert row["has_linked_originals"] is True and row["transfer_editable"] is False
        assert _ok(client.get(f"/transactions/{transfer}"))["transfer_editable"] is False
        resp = client.patch(f"/transactions/{transfer}", json={"amount": "260.00", "account": CARD})
        assert resp.status_code == 422, resp.text
        if status == "posted":
            # The reviewed edit says what it releases, and asks first.
            assert "edit-preview" in resp.text
            seen = _preview(client, transfer, {"amount": "260.00", "account": CARD})
            assert [m["kind"] for m in seen["remove_matches"]] == ["transfer"]
        else:
            assert "unlink it first" in resp.text

    def test_a_converted_bank_row_is_not_a_hand_made_transfer(
        self, client: TestClient, migrated_engine: Engine
    ) -> None:
        bank = _imported(client, migrated_engine, CHECKING, "-80.00", today() - timedelta(days=2))
        converted = _ok(client.patch(f"/transactions/{bank}", json={"category": f"[{SAVINGS}]"}))
        assert converted["is_transfer"] is True and converted["has_linked_originals"] is False
        assert converted["transfer_editable"] is False
        for account in (CHECKING, SAVINGS):
            row = _row(client, account, converted["id"], ["pending", "posted"])
            assert row["transfer_editable"] is False
        resp = client.patch(
            f"/transactions/{converted['id']}", json={"amount": "-90.00", "account": CHECKING}
        )
        assert resp.status_code == 422 and "convert it back to a category" in resp.text


@pytest.mark.usefixtures("seeded")
class TestTransferEditable:
    @pytest.mark.parametrize("status", ["expected", "pending", "posted"])
    def test_true_for_a_hand_made_transfer_in_every_live_status(
        self, client: TestClient, status: str
    ) -> None:
        transfer = _transfer(client, "100.00", status)
        assert _ok(client.get(f"/transactions/{transfer}"))["transfer_editable"] is True
        for account in (CHECKING, SAVINGS):
            assert _row(client, account, transfer, [status])["transfer_editable"] is True

    def test_an_agents_transfer_counts_and_other_rows_do_not(self, client: TestClient) -> None:
        token = _ok(client.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]}))
        headers = {"Authorization": f"Bearer {token['token']}"}
        transfer = _transfer(client, "40.00", "pending", headers=headers)
        flat = _ok(
            client.post(
                "/transactions",
                json={
                    "account": CHECKING,
                    "category": DINING,
                    "amount": "-12.00",
                    "date": today().isoformat(),
                    "status": "posted",
                },
            )
        )["id"]
        page = _ok(
            client.get(
                "/transactions",
                params={"account": CHECKING, "status": ["pending", "posted"], "limit": 200},
            )
        )
        flags = {r["id"]: r["transfer_editable"] for r in page["items"]}
        assert flags == {transfer: True, flat: False}

    def test_a_schedules_transfer_is_not_hand_made(self, client: TestClient) -> None:
        schedule = _ok(
            client.post(
                "/schedules",
                json={
                    "name": "Monthly saving",
                    "account": CHECKING,
                    "counterparty_account": SAVINGS,
                    "rrule": "FREQ=MONTHLY",
                    "amount": "-50.00",
                },
            )
        )
        instance = _ok(client.get(f"/schedules/{schedule['id']}"))["instances"][0]
        detail = _ok(client.get(f"/transactions/{instance['transaction_id']}"))
        assert detail["is_transfer"] is True and detail["transfer_editable"] is False
