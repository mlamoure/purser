# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A transaction's history (issue #981, decision 181): who or what created
it, when, and every later change across its correction chain, on REST
``GET /transactions/{id}/history`` and the MCP tool
``get_transaction_history``.

Synthetic data only: users at example.com, neutral token names.
"""

import hashlib
import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from purser import crypto, ledger
from purser.admin import service
from purser.core import ledger as core
from purser.models import ApiToken, AuditLog, Connection, RawFetch, User
from tests.conftest import ADMIN_CREDENTIALS, today
from tests.test_mcp import (  # noqa: F401 (fixture re-export)
    LiveServer,
    _mcp_call,
    live_server,
)

ADMIN_EMAIL = ADMIN_CREDENTIALS["email"]
MEMBER_EMAIL = "member@example.com"
MEMBER_NAME = "Sam Example"


def _bearer(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


# What a JSON answer holds that can never carry an amount (#1101): random
# ids, and dates and timestamps. A substring check for an amount's digits
# looks only at the rest, so an id that happens to contain them cannot fail it.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?)?")


def _without_ids(answer: Any) -> str:
    """The answer's text with every uuid and every date or timestamp taken out."""
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    return _STAMP.sub("", _UUID.sub("", text))


def _history(client: TestClient, tx_id: str, raw: str | None = None, **params: Any) -> Any:
    resp = client.get(
        f"/transactions/{tx_id}/history",
        params=params,
        headers=_bearer(raw) if raw else None,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
def world(admin_client: TestClient, db_session: Session) -> dict[str, Any]:
    """Accounts and categories, the admin's API tokens, and a member with a
    browser sign-in and an API token of their own."""
    c = admin_client
    assert (
        c.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        ).status_code
        == 201
    )
    for name, path in [
        ("Shopping", "expenses.shopping"),
        ("Dining", "expenses.dining"),
        ("Groceries", "expenses.groceries"),
    ]:
        resp = c.post("/categories", json={"name": name, "type": "category_expense", "path": path})
        assert resp.status_code == 201, resp.text
    tokens: dict[str, str] = {}
    for name, scopes in [
        ("my-agent", ["read", "write"]),
        ("other-agent", ["read", "write"]),
        ("admin-agent", ["read", "write", "admin"]),
    ]:
        resp = c.post("/tokens", json={"name": name, "scopes": scopes})
        assert resp.status_code == 201, resp.text
        tokens[name] = resp.json()["token"]
    member = service.create_user(
        db_session,
        email=MEMBER_EMAIL,
        password=None,
        display_name=MEMBER_NAME,
        actor_token_id=None,
    )
    _, tokens["member-session"] = service.create_token(
        db_session,
        user=member,
        name=f"session:password:{MEMBER_EMAIL}",
        scopes=service.MEMBER_SESSION_SCOPES,
        kind="session",
        actor_token_id=None,
    )
    _, tokens["member-agent"] = service.create_token(
        db_session, user=member, name="member-agent", scopes=["read", "write"], actor_token_id=None
    )
    db_session.commit()
    admin = db_session.query(User).filter(User.email == ADMIN_EMAIL).one()
    return {"tokens": tokens, "admin_id": str(admin.id), "member_id": str(member.id)}


def _token_id(db_session: Session, name: str) -> str:
    return str(db_session.query(ApiToken).filter(ApiToken.name == name).one().id)


def _create(client: TestClient, raw: str | None = None, **body: Any) -> str:
    payload = {
        "account": "assets.checking",
        "category": "expenses.shopping",
        "amount": "-42.17",
        "date": (today() - timedelta(days=2)).isoformat(),
        "payee": "Example Store",
        "status": "posted",
        **body,
    }
    resp = client.post("/transactions", json=payload, headers=_bearer(raw) if raw else None)
    assert resp.status_code in (200, 201), resp.text
    return str(resp.json()["id"])


def _recategorize(client: TestClient, tx_id: str, category: str, raw: str) -> str:
    resp = client.patch(f"/transactions/{tx_id}", json={"category": category}, headers=_bearer(raw))
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


def _bank_row(db_session: Session, *, amount: str = "-58.20") -> str:
    """A posted row the bank feed delivered: a SimpleFIN connection, its
    archived fetch, and the import row."""
    connection = Connection(provider="simplefin", status="active")
    db_session.add(connection)
    db_session.flush()
    body = f'{{"accounts": [], "nonce": "{uuid.uuid4()}"}}'
    raw = RawFetch(
        connection_id=connection.id,
        source="simplefin",
        content_hash=hashlib.sha256(body.encode()).hexdigest(),
        payload_enc=crypto.encrypt(body),
    )
    db_session.add(raw)
    db_session.flush()
    tx = ledger.create_flat_transaction(
        db_session,
        account_ref="assets.checking",
        category_ref="expenses.shopping",
        amount=Decimal(amount),
        date=today() - timedelta(days=3),
        payee_name="Example Market",
        requested_status=core.Status.POSTED,
        origin=core.Origin.IMPORT,
        token=None,
        source_fetch_id=raw.id,
    )
    db_session.commit()
    return str(tx.id)


class TestCreated:
    def test_a_browser_sign_in(self, world: dict[str, Any], admin_client: TestClient) -> None:
        tx = _create(admin_client)
        body = _history(admin_client, tx)
        created = body["created"]
        assert created["source"] == "person"
        assert created["channel"] == "ui"
        assert created["actor"] == {
            "kind": "person",
            "is_you": True,
            "user": {"id": world["admin_id"], "name": ADMIN_EMAIL, "is_you": True},
            "token": None,
        }
        assert created["feed"] is None and created["file"] is None and created["purser"] is None
        assert body["transaction_id"] == tx
        assert body["changes"] == []
        assert body["retention_days"] == 90
        assert body["may_be_incomplete"] is False
        assert body["can_open_audit_log"] is True

    def test_no_raw_session_token_name_is_ever_returned(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        tx = _create(admin_client, world["tokens"]["member-session"])
        for raw in world["tokens"].values():
            assert (
                "session:"
                not in admin_client.get(f"/transactions/{tx}/history", headers=_bearer(raw)).text
            )

    def test_an_api_token_over_rest(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        tokens = world["tokens"]
        tx = _create(admin_client, tokens["my-agent"])
        own = _history(admin_client, tx, tokens["my-agent"])["created"]
        assert own["source"] == "api_token"
        assert own["channel"] == "rest"
        my_agent = _token_id(db_session, "my-agent")
        assert own["actor"] == {
            "kind": "api_token",
            "is_you": True,
            "user": {"id": world["admin_id"], "name": ADMIN_EMAIL, "is_you": True},
            "token": {"id": my_agent, "name": "my-agent", "revoked_at": None},
        }
        # A sibling agent token of the same user: the owner, not the name.
        sibling = _history(admin_client, tx, tokens["other-agent"])["created"]["actor"]
        assert sibling["token"] is None and sibling["is_you"] is False
        assert sibling["user"] == {"id": world["admin_id"], "name": ADMIN_EMAIL, "is_you": True}
        # The owner's browser sign-in and an admin-scoped token see it.
        for viewer in (None, tokens["admin-agent"]):
            actor = _history(admin_client, tx, viewer)["created"]["actor"]
            assert actor["token"]["name"] == "my-agent", viewer
        # Another user's browser sign-in sees the owner, not the token name.
        member = _history(admin_client, tx, tokens["member-session"])
        assert member["created"]["actor"]["token"] is None
        assert member["created"]["actor"]["user"]["name"] == ADMIN_EMAIL
        assert member["can_open_audit_log"] is False

    def test_a_revoked_token_says_when(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        tx = _create(admin_client, world["tokens"]["my-agent"])
        token = db_session.get(ApiToken, uuid.UUID(_token_id(db_session, "my-agent")))
        assert token is not None
        service.revoke_token(db_session, token=token, actor_token_id=None)
        db_session.commit()
        actor = _history(admin_client, tx)["created"]["actor"]
        assert actor["token"]["name"] == "my-agent"
        assert actor["token"]["revoked_at"] is not None

    def test_a_members_token_named_to_the_member_and_owner_named_to_everyone(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        tokens = world["tokens"]
        tx = _create(admin_client, tokens["member-agent"])
        by_member = _history(admin_client, tx, tokens["member-session"])["created"]["actor"]
        assert by_member["token"]["name"] == "member-agent"
        assert by_member["is_you"] is False  # the member's session is not the token
        assert by_member["user"] == {"id": world["member_id"], "name": MEMBER_NAME, "is_you": True}
        by_agent = _history(admin_client, tx, tokens["my-agent"])["created"]["actor"]
        assert by_agent["token"] is None
        assert by_agent["user"]["name"] == MEMBER_NAME

    def test_over_mcp(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        raw = world["tokens"]["my-agent"]
        [made] = _mcp_call(
            live_server.url,
            raw,
            [
                (
                    "create_transaction",
                    {
                        "account": "assets.checking",
                        "category": "expenses.dining",
                        "amount": "-12.40",
                        "date_": today().isoformat(),
                        "status": "posted",
                    },
                )
            ],
        )
        assert "error" not in made, made
        rest = _history(admin_client, made["id"], raw)
        assert rest["created"]["source"] == "api_token"
        assert rest["created"]["channel"] == "mcp"
        [answer] = _mcp_call(
            live_server.url, raw, [("get_transaction_history", {"transaction_id": made["id"]})]
        )
        assert "error" not in answer, answer
        assert answer["created"] == rest["created"]
        assert answer["changes"] == rest["changes"] == []

    def test_a_bank_feed_row(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        tx = _bank_row(db_session)
        created = _history(admin_client, tx)["created"]
        assert created["source"] == "bank_feed"
        assert created["actor"] is None and created["channel"] is None
        assert created["feed"]["provider"] == "simplefin"
        assert created["feed"]["connection"] is None
        assert created["feed"]["synced_at"]

    def test_a_file_import(self, world: dict[str, Any], admin_client: TestClient) -> None:
        qif = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            f"D{(today() - timedelta(days=20)).strftime('%m/%d/%Y')}\n"
            "T-31.09\nPExample Hardware\nLGroceries\n^\n"
        )
        resp = admin_client.post(
            "/import/qif", json={"content": qif, "account_map": {"Checking": "assets.checking"}}
        )
        assert resp.status_code == 200, resp.text
        [row] = admin_client.get(
            "/transactions", params={"account": "assets.checking", "payee": "Example Hardware"}
        ).json()["items"]
        created = _history(admin_client, row["id"])["created"]
        assert created["source"] == "file_import"
        assert created["file"]["format"] == "qif"
        assert created["actor"]["kind"] == "person" and created["actor"]["is_you"] is True
        assert created["channel"] == "ui"

    def test_a_purser_row_names_who_started_it(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        _create(admin_client, amount="100.00", category="expenses.shopping")
        checking = next(
            a["id"] for a in admin_client.get("/accounts").json() if a["path"] == "assets.checking"
        )
        resp = admin_client.post(
            f"/accounts/{checking}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": "125.00"},
        )
        assert resp.status_code == 200, resp.text
        adjustment = resp.json()["adjustment_tx_id"]
        body = _history(admin_client, adjustment)
        assert body["created"]["source"] == "purser"
        assert body["created"]["purser"] == {
            "kind": "reconciliation_adjustment",
            "label": "Reconciliation adjustment",
        }
        assert body["created"]["actor"]["kind"] == "person"
        accepted = admin_client.post(
            f"/transactions/{adjustment}/accept-adjustment", json={"note": "bank fee"}
        )
        assert accepted.status_code == 200, accepted.text
        [change] = _history(admin_client, adjustment)["changes"]
        assert change["action"] == "adjustment_accepted"
        assert change["detail"] == "bank fee"


class TestChanges:
    def test_a_bank_row_an_agent_recategorized_twice(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        raw = world["tokens"]["my-agent"]
        original = _bank_row(db_session)
        middle = _recategorize(admin_client, original, "expenses.dining", raw)
        head = _recategorize(admin_client, middle, "expenses.groceries", raw)
        body = _history(admin_client, head, raw)
        assert body["transaction_id"] == head
        assert body["created"]["source"] == "bank_feed"
        changes = body["changes"]
        assert [c["action"] for c in changes] == ["category_changed", "category_changed"]
        assert [c["detail"] for c in changes] == ["Dining → Groceries", "Shopping → Dining"]
        assert all(c["actor"]["token"]["name"] == "my-agent" for c in changes)
        assert all(c["channel"] == "rest" and c["request_id"] for c in changes)
        assert changes[0]["at"] >= changes[1]["at"]
        # Any row of the chain answers with the same history.
        for row in (original, middle):
            again = _history(admin_client, row, raw)
            assert again["transaction_id"] == row
            assert again["created"] == body["created"] and again["changes"] == changes

    def test_an_edit_names_what_changed_and_withhold_leaves_values_out(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        raw = world["tokens"]["my-agent"]
        tx = _create(admin_client, amount="-62.00", payee="Example Store")
        resp = admin_client.patch(
            f"/transactions/{tx}",
            json={"amount": "-64.18", "payee": "Example Bakery"},
            headers=_bearer(raw),
        )
        assert resp.status_code == 200, resp.text
        head = resp.json()["id"]
        [change] = _history(admin_client, head, raw)["changes"]
        assert change["action"] == "edited"
        assert "Amount: -62.00 → -64.18" in change["detail"]
        assert "Payee: Example Store → Example Bakery" in change["detail"]

        resp = admin_client.get(
            f"/transactions/{head}/history",
            params={"withhold": "payee,amount"},
            headers=_bearer(raw),
        )
        assert resp.status_code == 200, resp.text
        for secret in ("62.00", "64.18", "Example Store", "Example Bakery"):
            assert secret not in resp.text, secret
        withheld = resp.json()
        assert "Amount changed" in withheld["changes"][0]["detail"]
        assert "py_" in withheld["changes"][0]["detail"]
        assert set(withheld["withheld"]) == {"amount", "payee"}
        # The call row says what the answer withheld and returned.
        with_row = admin_client.get(
            "/audit/activity",
            params={"view": "technical", "limit": 50},
        ).json()["items"]
        call = next(
            i
            for i in with_row
            if i["action"] == "GET /transactions/{transaction_id}/history"
            and i["privacy"]
            and i["privacy"]["requested"]
        )
        assert call["privacy"]["requested"] == ["amount", "payee"]
        assert set(call["privacy"]["withheld"]) >= {"amount", "payee"}
        assert call["privacy"]["identifiable"] == []
        plain = next(
            i
            for i in with_row
            if i["action"] == "GET /transactions/{transaction_id}/history"
            and i["privacy"]
            and not i["privacy"]["requested"]
        )
        assert set(plain["privacy"]["identifiable"]) >= {"amount", "payee"}

    def test_a_void_and_its_restore(self, world: dict[str, Any], admin_client: TestClient) -> None:
        tx = _create(admin_client)
        resp = admin_client.post(
            f"/transactions/{tx}/void", json={"reason": "other", "note": "entered twice"}
        )
        assert resp.status_code == 200, resp.text
        zero = resp.json()["voided_id"]
        assert admin_client.post(f"/transactions/{zero}/restore").status_code == 200
        changes = _history(admin_client, tx)["changes"]
        assert [c["action"] for c in changes] == ["restored", "voided"]
        assert changes[1]["detail"] == "Other: entered twice"
        withheld = _history(admin_client, tx, withhold="description")["changes"]
        assert withheld[1]["detail"] == "Other: note withheld"

    def test_a_pending_row_the_bank_posted(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        """A manual pending posted by a person reads as created and posted."""
        tx = _create(admin_client, status="pending")
        assert admin_client.post(f"/transactions/{tx}/post").status_code == 200
        [change] = _history(admin_client, tx)["changes"]
        assert change["action"] == "posted" and change["label"] == "Posted"
        assert change["actor"]["kind"] == "person" and change["channel"] == "ui"


class TestPagingAndAccess:
    def test_paging_newest_first(self, world: dict[str, Any], admin_client: TestClient) -> None:
        raw = world["tokens"]["my-agent"]
        head = _create(admin_client)
        categories = ["expenses.dining", "expenses.groceries", "expenses.shopping"] * 2
        for category in categories:
            head = _recategorize(admin_client, head, category, raw)
        first = _history(admin_client, head, raw, limit=4)
        assert len(first["changes"]) == 4 and first["next_cursor"]
        second = _history(admin_client, head, raw, limit=4, cursor=first["next_cursor"])
        assert len(second["changes"]) == 2 and second["next_cursor"] is None
        details = [c["detail"] for c in first["changes"] + second["changes"]]
        assert details == [
            "Groceries → Shopping",
            "Dining → Groceries",
            "Shopping → Dining",
            "Groceries → Shopping",
            "Dining → Groceries",
            "Shopping → Dining",
        ]
        resp = admin_client.get(f"/transactions/{head}/history", params={"cursor": "not-a-cursor"})
        assert resp.status_code == 422
        assert admin_client.get(f"/transactions/{head}/history?limit=51").status_code == 422

    def test_404_exactly_when_the_detail_is_404(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        missing = uuid.uuid4()
        assert admin_client.get(f"/transactions/{missing}").status_code == 404
        assert admin_client.get(f"/transactions/{missing}/history").status_code == 404
        tx = _create(admin_client)
        for raw in world["tokens"].values():
            assert admin_client.get(f"/transactions/{tx}", headers=_bearer(raw)).status_code == 200
            assert (
                admin_client.get(f"/transactions/{tx}/history", headers=_bearer(raw)).status_code
                == 200
            )

    def test_read_scope_is_required(self, world: dict[str, Any], admin_client: TestClient) -> None:
        tx = _create(admin_client)
        resp = admin_client.post("/tokens", json={"name": "write-only", "scopes": ["write"]})
        raw = resp.json()["token"]
        assert (
            admin_client.get(f"/transactions/{tx}/history", headers=_bearer(raw)).status_code == 403
        )

    def test_retention_flags_an_original_older_than_it(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        # A pending row: a posted one is immutable, created_at included.
        tx = _create(admin_client, status="pending")
        db_session.execute(
            text(
                "UPDATE transactions SET created_at = created_at - interval '91 days' "
                "WHERE id = :id"
            ),
            {"id": tx},
        )
        # The creating audit row is gone with retention: the channel with it.
        db_session.execute(
            update(AuditLog)
            .where(AuditLog.entity_id == uuid.UUID(tx), AuditLog.action == "transaction.create")
            .values(at=AuditLog.at - timedelta(days=91))
        )
        db_session.execute(text("DELETE FROM audit_log WHERE at < now() - interval '90 days'"))
        db_session.commit()
        body = _history(admin_client, tx)
        assert body["may_be_incomplete"] is True
        assert body["created"]["source"] == "person"
        assert body["created"]["channel"] is None


class TestEdges:
    def test_an_unknown_action_reads_as_other_in_words(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        from purser import audit

        tx = _create(admin_client)
        audit.record(
            db_session,
            actor_token_id=None,
            action="transaction.something_new",
            entity_type="transaction",
            entity_id=uuid.UUID(tx),
            after={"x": 1},
        )
        db_session.commit()
        [change] = _history(admin_client, tx)["changes"]
        assert change["action"] == "other" and change["label"] == "Something new"
        assert change["actor"] == {"kind": "purser", "is_you": False, "user": None, "token": None}
        assert change["channel"] is None and change["request_id"] is None

    def test_a_reversal_answers_for_the_row_it_corrected(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        original = _create(admin_client)
        head = _recategorize(admin_client, original, "expenses.dining", world["tokens"]["my-agent"])
        reversal = db_session.execute(
            text("SELECT id FROM transactions WHERE reverses_id = :id"), {"id": original}
        ).scalar_one()
        assert admin_client.get(f"/transactions/{reversal}").status_code == 200
        body = _history(admin_client, str(reversal))
        assert body["transaction_id"] == original
        assert body["created"]["source"] == "person"
        assert [c["detail"] for c in body["changes"]] == ["Shopping → Dining"]
        assert _history(admin_client, head)["changes"] == body["changes"]


class TestReviewFixes:
    """Review findings on PR #989 (#981)."""

    def test_the_scan_cap_flags_the_list_as_incomplete(
        self, world: dict[str, Any], admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A chain with more change rows than one history reads says older
        changes may be missing, as retention does."""
        from purser import history

        raw = world["tokens"]["my-agent"]
        head = _create(admin_client)
        for category in ("expenses.dining", "expenses.groceries", "expenses.shopping"):
            head = _recategorize(admin_client, head, category, raw)
        assert _history(admin_client, head)["may_be_incomplete"] is False
        monkeypatch.setattr(history, "_SCAN_CAP", 2)
        body = _history(admin_client, head, limit=1)
        assert body["may_be_incomplete"] is True
        assert [c["detail"] for c in body["changes"]] == ["Groceries → Shopping"]
        older = _history(admin_client, head, limit=1, cursor=body["next_cursor"])
        assert older["next_cursor"] is None and older["may_be_incomplete"] is True
        monkeypatch.setattr(history, "_SCAN_CAP", 50)
        assert _history(admin_client, head)["may_be_incomplete"] is False

    def test_a_quicken_investment_import_names_who_imported_it(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        """The investment import archives under ``quicken`` and audits
        ``quicken.investments_import``: its cash rows say who imported them.
        Its archive row, cash row and audit row share one database
        transaction, as ``quicken_investments.commit`` writes them."""
        from purser import audit

        body = f'{{"investments": [], "nonce": "{uuid.uuid4()}"}}'
        db_session.add(
            RawFetch(
                connection_id=None,
                source="quicken",
                content_hash=hashlib.sha256(body.encode()).hexdigest(),
                payload_enc=crypto.encrypt(body),
            )
        )
        tx = ledger.create_flat_transaction(
            db_session,
            account_ref="assets.checking",
            category_ref="expenses.shopping",
            amount=Decimal("-18.40"),
            date=today() - timedelta(days=30),
            payee_name=None,
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=None,
        )
        audit.record(
            db_session,
            actor_token_id=uuid.UUID(_token_id(db_session, "my-agent")),
            action="quicken.investments_import",
            entity_type="system",
            after={"cash_rows_recorded": 1},
        )
        db_session.commit()
        created = _history(admin_client, str(tx.id))["created"]
        assert created["source"] == "file_import"
        assert created["file"]["format"] == "quicken"
        assert created["actor"]["kind"] == "api_token"
        assert created["actor"]["token"]["name"] == "my-agent"

    def test_withholding_payees_keeps_peoples_and_tokens_names(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        """A person or a token named like a payee is not a payee: the value
        scrub leaves their names alone."""
        raw = world["tokens"]["member-agent"]
        tx = _create(admin_client, raw, payee=MEMBER_NAME)
        _recategorize(admin_client, tx, "expenses.dining", raw)
        _create(admin_client, payee="member-agent")
        body = _history(admin_client, tx, world["tokens"]["member-session"], withhold="payee")
        for actor in (body["created"]["actor"], body["changes"][0]["actor"]):
            assert actor["user"]["name"] == MEMBER_NAME, actor
            assert actor["token"]["name"] == "member-agent", actor
        assert MEMBER_NAME in json.dumps(body)

    def test_a_token_owner_says_whether_it_is_the_caller(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        tokens = world["tokens"]
        tx = _create(admin_client, tokens["member-agent"])
        own = _history(admin_client, tx, tokens["member-session"])["created"]["actor"]
        assert own["user"] == {"id": world["member_id"], "name": MEMBER_NAME, "is_you": True}
        # The admin manages every token: it sees the name, and whose it is.
        admin = _history(admin_client, tx)["created"]["actor"]
        assert admin["token"]["name"] == "member-agent"
        assert admin["user"] == {"id": world["member_id"], "name": MEMBER_NAME, "is_you": False}

    def test_undoing_a_match_keeps_the_entrys_history(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        """The copy an undone match re-opens carries the entry on: its
        history is created when the entry was, and shows the match and its
        undoing; the old entry answers with the same history."""
        raw = world["tokens"]["my-agent"]
        entry = _create(
            admin_client,
            raw,
            status="expected",
            amount="-58.20",
            date=today().isoformat(),
            payee="Example Market",
        )
        bank = _bank_row(db_session)
        resp = admin_client.post("/matching/match", json={"expected_id": entry, "posted_id": bank})
        assert resp.status_code == 200, resp.text
        match_id = db_session.execute(
            text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
            {"e": entry},
        ).scalar_one()
        resp = admin_client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        copy = resp.json()["recreated_expected_id"]
        before = _history(admin_client, entry, raw)
        body = _history(admin_client, copy, raw)
        assert body["transaction_id"] == copy
        assert body["created"] == before["created"]
        assert body["created"]["source"] == "api_token"
        assert body["created"]["actor"]["token"]["name"] == "my-agent"
        assert [c["action"] for c in body["changes"]] == ["match_undone", "matched"]
        assert body["changes"][1]["detail"] == "Settled by a bank row"
        assert body["changes"] == before["changes"]
        # The bank row shows the settlement and its undoing, not the entry.
        assert [c["action"] for c in _history(admin_client, bank)["changes"]] == [
            "match_undone",
            "matched",
        ]

    def test_mcp_answers_five_changes_and_leaves_empty_keys_out(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        raw = world["tokens"]["my-agent"]
        head = _create(admin_client)
        for category in ["expenses.dining", "expenses.groceries", "expenses.shopping"] * 2:
            head = _recategorize(admin_client, head, category, raw)
        [answer] = _mcp_call(
            live_server.url, raw, [("get_transaction_history", {"transaction_id": head})]
        )
        assert "error" not in answer, answer
        assert len(answer["changes"]) == 5 and answer["next_cursor"]
        assert len(_history(admin_client, head, raw)["changes"]) == 6
        # A category change has no category_source: the key is left out.
        assert all(k in answer["changes"][0] for k in ("detail", "channel", "request_id"))
        assert "category_source" not in answer["changes"][0]


class TestReleaseFixes1003:
    """Release review of #981 (#1003): amounts quoted without cents under
    ``withhold=amount``, the service's own payee branch, and a lineage
    longer than ``lineage``'s walks follow."""

    @pytest.mark.parametrize("ids", ["random", "f1200617"])
    def test_withhold_amount_removes_the_rows_amount_in_every_spelling(
        self,
        world: dict[str, Any],
        admin_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        ids: str,
    ) -> None:
        """Free text quoting the row's amount as a whole number ("Rent 1200"),
        with thousands separators or with cents loses it, as
        ``GET /transactions/{id}?withhold=amount`` does, and the answer and
        its call row say an amount was withheld. The answers' ids and
        timestamps are not looked at (#1101): the second run forces every
        id Python draws, the request id included, to start ``f1200617``."""
        if ids != "random":
            real = uuid.uuid4

            def forced() -> uuid.UUID:
                return uuid.UUID(ids + real().hex[len(ids) :])

            monkeypatch.setattr(uuid, "uuid4", forced)
        raw = world["tokens"]["my-agent"]
        tx = _create(admin_client, amount="-1200.00", memo="Rent 1200 June")
        resp = admin_client.patch(
            f"/transactions/{tx}",
            json={"memo": "Rent 1200 paid, also $1,200 and 1200.00"},
            headers=_bearer(raw),
        )
        assert resp.status_code == 200, resp.text
        head = resp.json()["id"]
        resp = admin_client.post(
            f"/transactions/{head}/void", json={"reason": "other", "note": "dup of the 1200 rent"}
        )
        assert resp.status_code == 200, resp.text

        detail = admin_client.get(f"/transactions/{head}?withhold=amount", headers=_bearer(raw))
        assert detail.status_code == 200, detail.text
        body = _history(admin_client, head, raw, withhold="amount")
        for answer in (_without_ids(detail.text), _without_ids(body["changes"])):
            assert "1200" not in answer and "1,200" not in answer, answer
        voided, edited, added = body["changes"]
        assert voided["detail"] == "Other: dup of the [withheld] rent"
        # A memo (decision 413) is the person's text: amounts in it are withheld.
        assert (edited["label"], edited["detail"]) == (
            "Memo changed",
            "Rent [withheld] paid, also $[withheld] and [withheld]",
        )
        assert (added["label"], added["detail"]) == ("Memo added", "Rent [withheld] June")
        assert body["withheld"] == ["amount"]
        call = next(
            i
            for i in admin_client.get(
                "/audit/activity", params={"view": "technical", "limit": 50}
            ).json()["items"]
            if i["action"] == "GET /transactions/{transaction_id}/history"
            and i["privacy"]
            and i["privacy"]["requested"] == ["amount"]
        )
        assert "amount" in call["privacy"]["withheld"], call
        assert "amount" not in call["privacy"]["identifiable"], call
        # Without withhold the words are the person's own.
        plain = _history(admin_client, head, raw)["changes"]
        assert plain[0]["detail"] == "Other: dup of the 1200 rent"

    def test_withhold_amount_removes_split_lines_and_a_matched_bills_amount(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        """The amounts the entry is about count too: a split's lines and the
        bill a bank row settled; and a category named with one."""
        raw = world["tokens"]["my-agent"]
        resp = admin_client.post(
            "/categories",
            json={"name": "Parking 200", "type": "category_expense", "path": "expenses.parking"},
        )
        assert resp.status_code == 201, resp.text
        tx = _create(admin_client, amount="-1200.00")
        resp = admin_client.patch(
            f"/transactions/{tx}",
            json={"memo": "rent 1000 and parking 200"},
            headers=_bearer(raw),
        )
        assert resp.status_code == 200, resp.text
        resp = admin_client.put(
            f"/transactions/{resp.json()['id']}/split",
            json={
                "lines": [
                    {"category": "expenses.shopping", "amount": "-1000.00"},
                    {"category": "expenses.parking", "amount": "-200.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        resp_id = resp.json()["transaction_id"]
        body = _history(admin_client, resp_id, raw, withhold="amount")
        dumped = json.dumps([c["detail"] for c in body["changes"]], ensure_ascii=False)
        for amount in ("1000", "200", "1200"):
            assert re.search(rf"(?<![\d.]){amount}(?!\d)", dumped) is None, (amount, dumped)
        assert "rent [withheld] and parking [withheld]" in dumped
        assert body["withheld"] == ["amount"]
        parked = _recategorize(
            admin_client, _create(admin_client, amount="-200.00"), "expenses.parking", raw
        )
        [change] = _history(admin_client, parked, raw, withhold="amount")["changes"]
        assert change["detail"] == "Shopping → Parking [withheld]", change

        entry = _create(
            admin_client, raw, status="expected", amount="-1250.00", date=today().isoformat()
        )
        bank = _bank_row(db_session, amount="-1200.00")
        resp = admin_client.post("/matching/match", json={"expected_id": entry, "posted_id": bank})
        assert resp.status_code == 200, resp.text
        resp = admin_client.patch(
            f"/transactions/{bank}",
            json={"memo": "the 1250 bill, 1200 after a credit"},
            headers=_bearer(raw),
        )
        assert resp.status_code == 200, resp.text
        body = _history(admin_client, resp.json()["id"], raw, withhold="amount")
        dumped = json.dumps([c["detail"] for c in body["changes"]], ensure_ascii=False)
        assert "1250" not in dumped and "1200" not in dumped, dumped
        assert "the [withheld] bill, [withheld] after a credit" in dumped

    def test_the_service_withholds_payees_itself(
        self, world: dict[str, Any], admin_client: TestClient, db_session: Session
    ) -> None:
        """The service's payee branch, without the REST and MCP value scrub
        behind it: an edit's payees become references and a rule's rename
        (whose payee may be gone from the dictionary) says only that it
        renamed."""
        from purser import audit, history

        raw = world["tokens"]["my-agent"]
        tx = _create(admin_client, payee="Example Store")
        resp = admin_client.patch(
            f"/transactions/{tx}", json={"payee": "Example Bakery"}, headers=_bearer(raw)
        )
        assert resp.status_code == 200, resp.text
        head = resp.json()["id"]
        audit.record(
            db_session,
            actor_token_id=None,
            action="transaction.rename",
            entity_type="transaction",
            entity_id=uuid.UUID(head),
            after={"payee": "Example Merged Away Co"},
        )
        db_session.commit()
        caller = db_session.query(ApiToken).filter(ApiToken.name == "my-agent").one()

        def details(withheld: set[str]) -> tuple[str | None, str | None]:
            answer = history.transaction_history(
                db_session, tx_id=uuid.UUID(head), caller=caller, withheld=withheld
            )
            by_label = {c.label: c.detail for c in answer.changes}
            return by_label["Payee renamed"], by_label["Edited"]

        renamed, edited = details({"payee"})
        assert renamed is None
        assert edited is not None and edited.startswith("Payee: py_") and " → py_" in edited
        for name in ("Example Store", "Example Bakery", "Example Merged Away Co"):
            assert name not in f"{renamed} {edited}", name
        assert details(set()) == (
            "to Example Merged Away Co",
            "Payee: Example Store → Example Bakery",
        )

    # Its own time limit (#1444): about 1.5 minutes on a loaded developer
    # box, and CI runs about three times slower.
    @pytest.mark.timeout(600)
    def test_a_row_corrected_more_times_than_the_walks_follow(
        self, world: dict[str, Any], admin_client: TestClient
    ) -> None:
        """65 corrections, one more than ``lineage``'s walks follow: asked
        from its newest rows the history does not name the row the walk
        stopped on as the maker (a person made it, an API token corrected
        it), and every answer says changes may be missing."""
        from purser import lineage

        raw = world["tokens"]["my-agent"]
        original = _create(admin_client)  # the admin's browser sign-in
        rows = [original]
        categories = ["expenses.dining", "expenses.groceries", "expenses.shopping"]
        for i in range(lineage._MAX_HOPS + 1):
            rows.append(_recategorize(admin_client, rows[-1], categories[i % 3], raw))
        for asked in (rows[-1], rows[40]):
            body = _history(admin_client, asked, raw, limit=1)
            assert body["created"]["source"] == "person"
            assert body["may_be_incomplete"] is True
        body = _history(admin_client, original, raw, limit=1)
        assert body["created"]["source"] == "person" and body["created"]["channel"] == "ui"
        assert body["may_be_incomplete"] is True
        # A chain the walks follow whole is not flagged.
        short = _recategorize(admin_client, _create(admin_client), "expenses.dining", raw)
        assert _history(admin_client, short, raw)["may_be_incomplete"] is False
