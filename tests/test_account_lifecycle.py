"""Account lifecycle: rename, hide, close, reopen (issue #124, DESIGN §3.4).

Exercised end-to-end against real Postgres. The close invariant — an account
carries exactly zero balance into closure via a guided adjustment posted as an
ordinary transaction — gets a property-based test; read-only enforcement is
proven across every write path; the DB trigger is the structural backstop.
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from purser import assets, crypto, ledger, matching, networth, transfers
from purser.core import ledger as core
from purser.feed import service as feed_service
from purser.models import Account, ApiToken, AuditLog, Connection, User
from tests.conftest import now, today
from tests.test_feed import ACCESS_URL, make_transport, payload_of

# --------------------------------------------------------------------------
# API-level fixture (mirrors tests/test_ledger_api.py)
# --------------------------------------------------------------------------


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    """Admin session + a small chart of accounts; returns name -> id."""

    def acct(name: str, type_: str, path: str, parent_id: str | None = None) -> dict:
        body: dict = {"name": name, "type": type_, "path": path}
        if parent_id:
            body["parent_id"] = parent_id
        endpoint = "/categories" if type_.startswith("category_") else "/accounts"
        resp = admin_client.post(endpoint, json=body)
        assert resp.status_code == 201, resp.text
        return resp.json()

    checking = acct("Checking", "checking", "assets.checking")
    savings = acct("Savings", "savings", "assets.savings")
    expenses = acct("Expenses", "category_expense", "expenses")
    dining = acct("Dining", "category_expense", "expenses.dining", expenses["id"])
    income = acct("Income", "category_income", "income")
    salary = acct("Salary", "category_income", "income.salary", income["id"])
    return {
        "checking": checking["id"],
        "savings": savings["id"],
        "checking_path": checking["path"],
        "dining": dining["path"],
        "salary": salary["path"],
    }


def _post_balance(client: TestClient, account_id: str, category: str, amount: str) -> str:
    """Create then post a transaction so the account carries a POSTED balance
    (posted, not pending — pending would block a close)."""
    resp = client.post(
        "/transactions",
        json={
            "account": account_id,
            "category": category,
            "amount": amount,
            "date": today().isoformat(),
            "payee": "Seed",
        },
    )
    assert resp.status_code == 201, resp.text
    tx_id = resp.json()["id"]
    assert client.post(f"/transactions/{tx_id}/post").status_code == 200
    return tx_id


# --------------------------------------------------------------------------
# db_session helpers (service-level tests)
# --------------------------------------------------------------------------


def _commit_token(session: Session, suffix: str) -> ApiToken:
    user = User(email=f"user_{suffix}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id, name=f"tok_{suffix}", token_hash=uuid.uuid4().hex, scopes=["write"]
    )
    session.add(token)
    session.flush()
    return token


# --------------------------------------------------------------------------
# Property: closing zeroes any balance via the guided adjustment
# --------------------------------------------------------------------------

_balances_2dp = st.decimals(
    min_value=Decimal("-9999.99"),
    max_value=Decimal("9999.99"),
    allow_nan=False,
    allow_infinity=False,
    places=2,
)


class TestCloseZeroesBalance:
    @settings(
        max_examples=15,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(balance=_balances_2dp)
    def test_close_drives_balance_to_exactly_zero(
        self, db_session: Session, balance: Decimal
    ) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        account = ledger.create_account(
            db_session,
            name=f"Acct {suffix}",
            type_="checking",
            path=f"assets.acct_{suffix}",
            actor_token_id=token.id,
        )
        seed = ledger.ensure_category_path(db_session, "income.seed", actor_token_id=token.id)
        if balance != 0:
            ledger.create_flat_transaction(
                db_session,
                account_ref=str(account.id),
                category_ref=str(seed.id),
                amount=balance,
                date=today(),
                requested_status=core.Status.POSTED,
                token=token,
            )
        assert ledger.account_balances(db_session, [account.id]).get(
            account.id, Decimal(0)
        ) == core.quantize(balance)

        result = ledger.close_account(
            db_session,
            account_id=account.id,
            adjustment_category="expenses.adjustments",
            token=token,
        )
        final = ledger.account_balances(db_session, [account.id]).get(account.id, Decimal(0))
        assert final == Decimal("0")
        if balance != 0:
            assert result["adjustment_tx_id"] is not None
            adj = ledger.get_transaction(db_session, result["adjustment_tx_id"])
            real_leg = next(p for p in adj.postings if not p.account.is_virtual)
            assert Decimal(real_leg.amount) == core.quantize(-balance)
            assert adj.status == core.Status.POSTED.value
        else:
            assert result["adjustment_tx_id"] is None


# --------------------------------------------------------------------------
# Read-only enforcement: no new posting on a closed account
# --------------------------------------------------------------------------


# What a person, an agent and a REST client read when a write is refused (#1714).
REFUSAL = (
    "account assets.checking is closed, so it cannot take this change. Reopen it first: "
    "Account options in the app, the reopen_account tool over MCP, or "
    "POST /accounts/{id}/reopen over REST."
)


class TestClosedIsReadOnly:
    def _closed_account(self, client: TestClient, seeded: dict[str, str]) -> str:
        """Give checking a posted balance, then close it (with adjustment)."""
        _post_balance(client, seeded["checking"], seeded["dining"], "-25.00")
        resp = client.post(
            f"/accounts/{seeded['checking']}/close",
            json={"adjustment_category": "expenses.adjustments"},
        )
        assert resp.status_code == 200, resp.text
        return seeded["checking"]

    def test_flat_create_blocked(self, seeded: dict[str, str], client: TestClient) -> None:
        acct = self._closed_account(client, seeded)
        resp = client.post(
            "/transactions",
            json={
                "account": acct,
                "category": seeded["dining"],
                "amount": "-5.00",
                "date": today().isoformat(),
            },
        )
        assert resp.status_code == 422
        assert resp.json()["detail"] == REFUSAL

    def test_transfer_create_blocked(self, seeded: dict[str, str], client: TestClient) -> None:
        acct = self._closed_account(client, seeded)
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": acct,
                "to_account": seeded["savings"],
                "amount": "10.00",
                "date": today().isoformat(),
            },
        )
        assert resp.status_code == 422
        assert resp.json()["detail"] == REFUSAL

    def test_the_checks_beside_the_posting_one_give_the_same_refusal(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        """#1714: a reconcile, a schedule on the account, a scheduled transfer
        or line to it and a split line to it never reach the posting check."""
        paused = client.post(
            "/schedules",
            json={
                "account": seeded["checking"],
                "category": seeded["dining"],
                "amount": "-7.00",
                "rrule": "FREQ=MONTHLY",
                "dtstart": (today() + timedelta(days=3)).isoformat(),
                "payee": "Example Paused",
            },
        ).json()["id"]
        assert client.post(f"/schedules/{paused}/pause").status_code == 200
        row = client.post(
            "/transactions",
            json={
                "account": seeded["savings"],
                "category": seeded["dining"],
                "amount": "-10.00",
                "date": today().isoformat(),
            },
        ).json()["id"]
        acct = self._closed_account(client, seeded)
        monthly = {
            "amount": "-10.00",
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "payee": "Example Transfer",
        }
        lines = [
            {"category": seeded["dining"], "amount": "-4.00"},
            {"category": f"[{seeded['checking_path']}]", "amount": "-6.00"},
        ]
        answers = {
            "reconcile": client.post(
                f"/accounts/{acct}/reconcile",
                json={"as_of": today().isoformat(), "statement_balance": "0.00"},
            ),
            "schedule on it": client.post(
                "/schedules", json={**monthly, "account": acct, "category": seeded["dining"]}
            ),
            "schedule resumed": client.post(f"/schedules/{paused}/resume"),
            "scheduled transfer to it": client.post(
                "/schedules",
                json={**monthly, "account": seeded["savings"], "counterparty_account": acct},
            ),
            "scheduled line to it": client.post(
                "/schedules", json={**monthly, "account": seeded["savings"], "lines": lines}
            ),
            "split line to it": client.put(f"/transactions/{row}/split", json={"lines": lines}),
        }
        for what, resp in answers.items():
            assert (resp.status_code, resp.json()["detail"]) == (422, REFUSAL), what

    def test_a_reset_and_the_split_entry_checks_give_the_same_refusal(
        self, seeded: dict[str, str], client: TestClient, db_session: Session
    ) -> None:
        """Closing voids or refuses what these three would meet, so the close
        is stamped here directly: each check is there for a close it raced."""
        from purser import replacement

        schedule = client.post(
            "/schedules",
            json={
                "account": seeded["savings"],
                "counterparty_account": seeded["checking"],
                "amount": "-10.00",
                "rrule": "FREQ=MONTHLY",
                "dtstart": (today() + timedelta(days=3)).isoformat(),
                "payee": "Example Transfer",
            },
        ).json()
        planned = client.get(f"/schedules/{schedule['id']}").json()["instances"][0]
        row = client.post(
            "/transactions",
            json={
                "account": seeded["savings"],
                "category": seeded["dining"],
                "amount": "-10.00",
                "date": today().isoformat(),
            },
        ).json()["id"]
        split = client.put(
            f"/transactions/{row}/split",
            json={
                "lines": [
                    {"category": seeded["dining"], "amount": "-4.00"},
                    {"category": f"[{seeded['checking_path']}]", "amount": "-6.00"},
                ]
            },
        )
        assert split.status_code == 200, split.text
        db_session.execute(
            text("UPDATE accounts SET closed_at = :at WHERE id = :id"),
            {"at": now(), "id": seeded["checking"]},
        )
        db_session.commit()

        reset = client.post(f"/transactions/{planned['transaction_id']}/reset-instance")
        assert (reset.status_code, reset.json()["detail"]) == (422, REFUSAL)
        kept = client.post("/merges/keep", json={"entries": [{"transaction_id": row}]})
        assert (kept.status_code, kept.json()["detail"]) == (422, REFUSAL)
        entry = ledger.get_transaction(db_session, uuid.UUID(planned["transaction_id"]))
        with pytest.raises(replacement.ClosedSplitSettlement) as refused:
            replacement.require_open_reopened_entry(db_session, entry)
        assert str(refused.value) == REFUSAL
        db_session.rollback()

    def test_closed_rows_allow_historical_correction(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        """Historical corrections keep the account closed for new bookings."""
        tx_id = _post_balance(client, seeded["checking"], seeded["dining"], "-25.00")
        assert (
            client.post(
                f"/accounts/{seeded['checking']}/close",
                json={"adjustment_category": "expenses.adjustments"},
            ).status_code
            == 200
        )
        resp = client.patch(f"/transactions/{tx_id}", json={"amount": "-30.00"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == tx_id
        assert resp.json()["amount"] == "-30.0000"

    def test_status_transition_blocked(self, db_session: Session) -> None:
        """transition_status refuses before anything else once the account is
        closed (the closed guard runs ahead of the posted-void check)."""
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        account = ledger.create_account(
            db_session,
            name="Chk",
            type_="checking",
            path=f"assets.tr_{suffix}",
            actor_token_id=token.id,
        )
        seed = ledger.ensure_category_path(db_session, "income.seed3", actor_token_id=token.id)
        tx = ledger.create_flat_transaction(
            db_session,
            account_ref=str(account.id),
            category_ref=str(seed.id),
            amount=Decimal("-10.00"),
            date=today(),
            requested_status=core.Status.POSTED,
            token=token,
        )
        ledger.close_account(
            db_session,
            account_id=account.id,
            adjustment_category="expenses.adjustments",
            token=token,
        )
        with pytest.raises(ledger.LedgerError, match="closed"):
            ledger.transition_status(
                db_session, tx_id=tx.id, new_status=core.Status.VOID, token=token
            )

    def test_raw_insert_trigger_backstop(
        self, seeded: dict[str, str], client: TestClient, db_session: Session
    ) -> None:
        """Even raw SQL can't insert a posting onto a closed account."""
        acct = self._closed_account(client, seeded)  # committed by the API client
        tx_id = db_session.execute(
            text(
                "INSERT INTO transactions (date, status, origin) "
                "VALUES (:d, 'pending', 'system') RETURNING id"
            ),
            {"d": today()},
        ).scalar_one()
        with pytest.raises((IntegrityError, ProgrammingError)) as exc:
            db_session.execute(
                text(
                    "INSERT INTO postings (transaction_id, account_id, amount) "
                    "VALUES (:tx, :acct, 1)"
                ),
                {"tx": tx_id, "acct": acct},
            )
            db_session.flush()
        assert "closed" in str(exc.value).lower()
        db_session.rollback()


# --------------------------------------------------------------------------
# Close precondition matrix
# --------------------------------------------------------------------------


class TestClosePreconditions:
    def test_nonzero_balance_without_category_422(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        _post_balance(client, seeded["checking"], seeded["dining"], "-40.00")
        resp = client.post(f"/accounts/{seeded['checking']}/close", json={})
        assert resp.status_code == 422
        assert "-40" in resp.json()["detail"]

    def test_live_pending_blocks_close(self, seeded: dict[str, str], client: TestClient) -> None:
        # A pending (unposted) row on the account.
        assert (
            client.post(
                "/transactions",
                json={
                    "account": seeded["checking"],
                    "category": seeded["dining"],
                    "amount": "-9.00",
                    "date": today().isoformat(),
                },
            ).status_code
            == 201
        )
        resp = client.post(
            f"/accounts/{seeded['checking']}/close",
            json={"adjustment_category": "expenses.adjustments"},
        )
        assert resp.status_code == 422
        assert "pending" in resp.json()["detail"]

    def test_active_schedule_blocks_close_and_names_it(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        sched = client.post(
            "/schedules",
            json={
                "name": "Rent",
                "account": seeded["checking"],
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
                "amount_type": "fixed",
                "amount": "-1000.00",
                "category": seeded["dining"],
            },
        )
        assert sched.status_code == 201, sched.text
        resp = client.post(
            f"/accounts/{seeded['checking']}/close",
            json={"adjustment_category": "expenses.adjustments"},
        )
        assert resp.status_code == 422
        assert "Rent" in resp.json()["detail"]

    def test_expected_instances_voided_on_close(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        # An expected row on the account (no active schedule) gets voided.
        exp = client.post(
            "/transactions",
            json={
                "account": seeded["checking"],
                "category": seeded["dining"],
                "amount": "-15.00",
                "date": (today() + timedelta(days=5)).isoformat(),
                "status": "expected",
            },
        )
        assert exp.status_code == 201, exp.text
        exp_id = exp.json()["id"]
        assert (
            client.post(
                f"/accounts/{seeded['checking']}/close",
                json={"adjustment_category": "expenses.adjustments"},
            ).status_code
            == 200
        )
        detail = client.get(f"/transactions/{exp_id}").json()
        assert detail["status"] == "void"


# --------------------------------------------------------------------------
# SimpleFIN unmap on close + map refusal (service-level, db_session)
# --------------------------------------------------------------------------


def _bank_lists(external_id: str) -> httpx.Client:
    """A bank that delivers ``external_id``: a mapping is saved only after the
    bank's current account list names it (#1887)."""
    return httpx.Client(transport=make_transport(payload_of([], account_id=external_id)))


class TestCloseUnmapsFeed:
    def test_close_unmaps_and_audits(self, db_session: Session) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        conn = Connection()
        db_session.add(conn)
        db_session.flush()
        account = ledger.create_account(
            db_session,
            name="Mapped",
            type_="checking",
            path=f"assets.mapped_{suffix}",
            actor_token_id=token.id,
        )
        account.connection_id = conn.id
        account.external_id = "ext-123"
        db_session.flush()

        ledger.close_account(
            db_session, account_id=account.id, adjustment_category=None, token=token
        )
        assert account.connection_id is None
        assert account.external_id is None
        unmap = db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "account.unmap", AuditLog.entity_id == account.id
            )
        ).scalar_one()
        assert unmap.before_after["after"]["reason"] == "closed"

        # Discovery would now see it as unmapped: no account holds that pair.
        holder = db_session.execute(
            select(Account).where(
                Account.connection_id == conn.id, Account.external_id == "ext-123"
            )
        ).scalar_one_or_none()
        assert holder is None

    def test_map_onto_closed_refused(self, db_session: Session) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        conn = Connection(credential_enc=crypto.encrypt(ACCESS_URL))
        db_session.add(conn)
        db_session.flush()
        account = ledger.create_account(
            db_session,
            name="Closed",
            type_="checking",
            path=f"assets.closed_{suffix}",
            actor_token_id=token.id,
        )
        ledger.close_account(
            db_session, account_id=account.id, adjustment_category=None, token=token
        )
        said = re.escape(REFUSAL.replace("assets.checking", account.path))
        with pytest.raises(feed_service.FeedError, match=said):
            feed_service.map_account(
                db_session,
                connection_id=conn.id,
                external_id="ext-9",
                account_id=account.id,
                actor_token_id=token.id,
                client=_bank_lists("ext-9"),
            )

    def test_reopen_then_remap_works(self, db_session: Session) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        conn = Connection(credential_enc=crypto.encrypt(ACCESS_URL))
        db_session.add(conn)
        db_session.flush()
        account = ledger.create_account(
            db_session,
            name="Reopenable",
            type_="checking",
            path=f"assets.reopen_{suffix}",
            actor_token_id=token.id,
        )
        ledger.close_account(
            db_session, account_id=account.id, adjustment_category=None, token=token
        )
        ledger.reopen_account(db_session, account_id=account.id, token=token)
        assert account.closed_at is None
        mapped = feed_service.map_account(
            db_session,
            connection_id=conn.id,
            external_id="ext-remap",
            account_id=account.id,
            actor_token_id=token.id,
            client=_bank_lists("ext-remap"),
        )
        assert mapped.external_id == "ext-remap"


# --------------------------------------------------------------------------
# Hide (list-endpoint-only) + rename
# --------------------------------------------------------------------------


class TestHide:
    def test_hide_filters_only_default_listing(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        assert (
            client.patch(f"/accounts/{seeded['checking']}", json={"hidden": True}).status_code
            == 200
        )

        default = client.get("/accounts").json()
        assert seeded["checking"] not in [a["id"] for a in default]
        with_hidden = client.get("/accounts", params={"include_hidden": True}).json()
        assert seeded["checking"] in [a["id"] for a in with_hidden]
        # Single-account GET still works.
        assert client.get(f"/accounts/{seeded['checking']}").status_code == 200

    def test_hide_does_not_change_net_worth(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        _post_balance(client, seeded["checking"], seeded["salary"], "500.00")
        before = client.get("/networth").json()["net_worth"]
        assert (
            client.patch(f"/accounts/{seeded['checking']}", json={"hidden": True}).status_code
            == 200
        )
        after = client.get("/networth").json()["net_worth"]
        assert Decimal(before) == Decimal(after)

    def test_hide_virtual_422(self, seeded: dict[str, str], client: TestClient) -> None:
        cat = client.get("/categories").json()
        dining_id = next(c["id"] for c in cat if c["path"] == seeded["dining"])
        resp = client.patch(f"/accounts/{dining_id}", json={"hidden": True})
        assert resp.status_code == 422
        assert "PATCH /categories" in resp.json()["detail"]


class TestRename:
    def test_rename_and_describe_keeps_path(
        self, seeded: dict[str, str], client: TestClient, db_session: Session
    ) -> None:
        resp = client.patch(
            f"/accounts/{seeded['checking']}",
            json={"name": "Everyday Checking", "description": "primary"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["name"] == "Everyday Checking"
        assert body["path"] == seeded["checking_path"]  # path immutable
        audit_row = db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "account.update",
                AuditLog.entity_id == uuid.UUID(seeded["checking"]),
            )
        ).scalar_one()
        assert audit_row.before_after["after"]["name"] == "Everyday Checking"

    def test_rename_virtual_422(self, seeded: dict[str, str], client: TestClient) -> None:
        cat = client.get("/categories").json()
        dining_id = next(c["id"] for c in cat if c["path"] == seeded["dining"])
        resp = client.patch(f"/accounts/{dining_id}", json={"name": "X"})
        assert resp.status_code == 422

    def test_rename_requires_write_scope(self, seeded: dict[str, str], client: TestClient) -> None:
        reader = client.post("/tokens", json={"name": "agent", "scopes": ["read"]})
        headers = {"Authorization": f"Bearer {reader.json()['token']}"}
        resp = client.patch(f"/accounts/{seeded['checking']}", json={"name": "X"}, headers=headers)
        assert resp.status_code == 403


class TestFeedStart:
    """feed_start set/clear via PATCH /accounts (#154, decision 40): explicit
    null clears, absent leaves unchanged, and the field is admin-gated while
    the rest of the update surface stays commit-scope."""

    def test_set_and_clear_feed_start(
        self, seeded: dict[str, str], client: TestClient, db_session: Session
    ) -> None:
        resp = client.patch(f"/accounts/{seeded['checking']}", json={"feed_start": "2026-04-15"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["feed_start"] == "2026-04-15"
        audit_row = db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "account.update",
                AuditLog.entity_id == uuid.UUID(seeded["checking"]),
            )
        ).scalar_one()
        assert audit_row.before_after["before"]["feed_start"] is None
        assert audit_row.before_after["after"]["feed_start"] == "2026-04-15"

        # Absent field leaves it unchanged...
        resp = client.patch(f"/accounts/{seeded['checking']}", json={"name": "Everyday"})
        assert resp.status_code == 200
        assert resp.json()["feed_start"] == "2026-04-15"
        # ...explicit null clears it.
        resp = client.patch(f"/accounts/{seeded['checking']}", json={"feed_start": None})
        assert resp.status_code == 200
        assert resp.json()["feed_start"] is None

    def test_feed_start_requires_admin_scope(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        commit = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {commit.json()['token']}"}
        # feed_start is feed configuration — commit scope is not enough...
        resp = client.patch(
            f"/accounts/{seeded['checking']}", json={"feed_start": "2026-04-15"}, headers=headers
        )
        assert resp.status_code == 403
        assert "admin" in resp.json()["detail"]
        # ...even as an explicit clear...
        resp = client.patch(
            f"/accounts/{seeded['checking']}", json={"feed_start": None}, headers=headers
        )
        assert resp.status_code == 403
        # ...while the same token still renames (commit surface unchanged).
        resp = client.patch(
            f"/accounts/{seeded['checking']}", json={"name": "Still Mine"}, headers=headers
        )
        assert resp.status_code == 200, resp.text

    def test_feed_start_virtual_422(self, seeded: dict[str, str], client: TestClient) -> None:
        cat = client.get("/categories").json()
        dining_id = next(c["id"] for c in cat if c["path"] == seeded["dining"])
        resp = client.patch(f"/accounts/{dining_id}", json={"feed_start": "2026-04-15"})
        assert resp.status_code == 422
        assert "PATCH /categories" in resp.json()["detail"]


# --------------------------------------------------------------------------
# Net worth cutoff at the close date
# --------------------------------------------------------------------------


class TestNetWorthCutoff:
    def test_a_closed_loan_drops_out_after_close_date(self, db_session: Session) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        account = ledger.create_account(
            db_session,
            name="Mortgage",
            type_="loan",
            path=f"liabilities.mortgage_{suffix}",
            actor_token_id=token.id,
        )
        # The cutoff compares `as_of` against the ledger day of `closed_at`,
        # which `close_account` stamps in UTC (issue #140): the test's day is
        # that same UTC day.
        as_of_val = today() - timedelta(days=30)
        assets.record_value_change(
            db_session,
            account_ref=str(account.id),
            as_of=as_of_val,
            amount=Decimal("-500000"),
            token=token,
        )

        # Before close: the loan counts.
        before = networth.net_worth_at(db_session, today() - timedelta(days=1))
        assert account.id in {b["account_id"] for b in before["breakdown"]}

        ledger.close_account(
            db_session,
            account_id=account.id,
            adjustment_category="expenses.adjustments",
            token=token,
        )
        # Read the stamp back instead of recomputing "today": it is the exact
        # value the cutoff compares against, so the assertions hold even if the
        # run straddles a UTC midnight.
        assert account.closed_at is not None
        close_date = account.closed_at.date()
        # From the close date onward: the loan drops out (postings are 0).
        after = networth.net_worth_at(db_session, close_date)
        assert account.id not in {b["account_id"] for b in after["breakdown"]}
        # History before the close date is untouched.
        historical = networth.net_worth_at(db_session, close_date - timedelta(days=1))
        assert account.id in {b["account_id"] for b in historical["breakdown"]}


class TestCloseOnAPastDay:
    """``closed_on`` (issue #810): an import closes an account on the day its
    source says it was closed, not on the day of the import."""

    def _account(self, session: Session) -> tuple[Account, ApiToken]:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(session, suffix)
        account = ledger.create_account(
            session,
            name="Example Old Loan",
            type_="loan",
            path=f"liabilities.old_loan_{suffix}",
            actor_token_id=token.id,
        )
        return account, token

    def test_the_stamp_is_that_ledger_day_and_net_worth_follows_it(
        self, db_session: Session
    ) -> None:
        account, token = self._account(db_session)
        assets.record_value_change(
            db_session,
            account_ref=str(account.id),
            as_of=today() - timedelta(days=400),
            amount=Decimal("-9000"),
            token=token,
        )
        closed_on = today() - timedelta(days=200)
        ledger.close_account(
            db_session,
            account_id=account.id,
            adjustment_category="expenses.adjustments",
            token=token,
            closed_on=closed_on,
        )
        assert account.closed_at is not None
        assert account.closed_at.date() == closed_on
        counted = networth.net_worth_at(db_session, closed_on - timedelta(days=1))
        assert account.id in {b["account_id"] for b in counted["breakdown"]}
        dropped = networth.net_worth_at(db_session, closed_on)
        assert account.id not in {b["account_id"] for b in dropped["breakdown"]}
        audit_row = db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "account.close", AuditLog.entity_id == account.id
            )
        ).scalar_one()
        assert audit_row.before_after["after"]["closed_at"].startswith(closed_on.isoformat())

    def test_today_is_allowed_and_never_stamps_the_future(self, db_session: Session) -> None:
        account, token = self._account(db_session)
        ledger.close_account(
            db_session,
            account_id=account.id,
            adjustment_category=None,
            token=token,
            closed_on=today(),
        )
        assert account.closed_at is not None
        assert account.closed_at.date() == today()
        assert account.closed_at <= now()

    def test_a_future_day_and_a_day_before_the_last_transaction_are_refused(
        self, db_session: Session
    ) -> None:
        account, token = self._account(db_session)
        category = ledger.ensure_category_path(
            db_session, "expenses.interest", actor_token_id=token.id
        )
        for offset, amount in ((90, "-50.00"), (30, "50.00")):
            ledger.create_flat_transaction(
                db_session,
                account_ref=str(account.id),
                category_ref=str(category.id),
                amount=Decimal(amount),
                date=today() - timedelta(days=offset),
                requested_status=core.Status.POSTED,
                token=token,
            )
        with pytest.raises(ledger.LedgerError, match="in the future"):
            ledger.close_account(
                db_session,
                account_id=account.id,
                adjustment_category=None,
                token=token,
                closed_on=today() + timedelta(days=1),
            )
        with pytest.raises(ledger.LedgerError, match="after closed_on"):
            ledger.close_account(
                db_session,
                account_id=account.id,
                adjustment_category=None,
                token=token,
                closed_on=today() - timedelta(days=60),
            )
        assert account.closed_at is None
        # An operator command has no token: the close is audited with no actor.
        ledger.close_account(
            db_session,
            account_id=account.id,
            adjustment_category=None,
            token=None,
            closed_on=today() - timedelta(days=30),
        )
        assert account.closed_at is not None
        audit_row = db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "account.close", AuditLog.entity_id == account.id
            )
        ).scalar_one()
        assert audit_row.actor_token_id is None

    def test_the_close_endpoint_takes_a_past_day(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        """``as_of`` on ``POST /accounts/{id}/close`` (#857): closed as of
        that day, its closing adjustment dated that day too; a future day and
        a day before the last transaction are refused."""
        account = seeded["checking"]
        resp = client.post(
            "/transactions",
            json={
                "account": account,
                "category": seeded["dining"],
                "amount": "-25.00",
                "date": (today() - timedelta(days=40)).isoformat(),
                "payee": "Seed",
            },
        )
        assert resp.status_code == 201, resp.text
        assert client.post(f"/transactions/{resp.json()['id']}/post").status_code == 200
        body = {"adjustment_category": "expenses.adjustments"}
        for refused in (today() + timedelta(days=1), today() - timedelta(days=41)):
            resp = client.post(
                f"/accounts/{account}/close", json={**body, "as_of": refused.isoformat()}
            )
            assert resp.status_code == 422, resp.text
        closed_on = today() - timedelta(days=10)
        resp = client.post(
            f"/accounts/{account}/close", json={**body, "as_of": closed_on.isoformat()}
        )
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert out["closed_at"].startswith(closed_on.isoformat())
        adjustment = client.get(f"/transactions/{out['adjustment_tx_id']}").json()
        assert adjustment["date"] == closed_on.isoformat()


# --------------------------------------------------------------------------
# System pools skip closed accounts (matching smoke)
# --------------------------------------------------------------------------


class TestPoolHygiene:
    def test_closed_one_sider_leaves_the_transfer_pool(self, db_session: Session) -> None:
        suffix = uuid.uuid4().hex[:10]
        token = _commit_token(db_session, suffix)
        checking = ledger.create_account(
            db_session,
            name="Chk",
            type_="checking",
            path=f"assets.chk_{suffix}",
            actor_token_id=token.id,
        )
        savings = ledger.create_account(
            db_session,
            name="Sav",
            type_="savings",
            path=f"assets.sav_{suffix}",
            actor_token_id=token.id,
        )
        cat = ledger.ensure_category_path(db_session, "income.seed2", actor_token_id=token.id)
        # Import-origin one-sided rows forming a transfer pair.
        ledger.create_flat_transaction(
            db_session,
            account_ref=str(checking.id),
            category_ref=str(cat.id),
            amount=Decimal("-100.00"),
            date=today(),
            description="transfer to savings",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=token,
        )
        ledger.create_flat_transaction(
            db_session,
            account_ref=str(savings.id),
            category_ref=str(cat.id),
            amount=Decimal("100.00"),
            date=today(),
            description="transfer from checking",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=token,
        )
        # Both open: checking's row is in the pool.
        pool_open = {
            matching._real_leg(t).account_id  # type: ignore[union-attr]
            for t in matching._one_sided_import_rows(db_session)
        }
        assert checking.id in pool_open and savings.id in pool_open

        ledger.close_account(
            db_session,
            account_id=checking.id,
            adjustment_category="expenses.adjustments",
            token=token,
        )
        pool_closed = {
            matching._real_leg(t).account_id  # type: ignore[union-attr]
            for t in matching._one_sided_import_rows(db_session)
        }
        assert checking.id not in pool_closed  # filtered out
        assert savings.id in pool_closed
        # The auto-linker runs without crashing and links nothing.
        stats = transfers.auto_link_pass(db_session)
        assert stats["transfers_auto_linked"] == 0


# --------------------------------------------------------------------------
# Reopen round-trip
# --------------------------------------------------------------------------


def test_reopen_makes_account_writable_again(seeded: dict[str, str], client: TestClient) -> None:
    _post_balance(client, seeded["checking"], seeded["dining"], "-12.00")
    assert (
        client.post(
            f"/accounts/{seeded['checking']}/close",
            json={"adjustment_category": "expenses.adjustments"},
        ).status_code
        == 200
    )
    # Closed: a write is refused.
    blocked = client.post(
        "/transactions",
        json={
            "account": seeded["checking"],
            "category": seeded["dining"],
            "amount": "-3.00",
            "date": today().isoformat(),
        },
    )
    assert blocked.status_code == 422
    # Reopen, then the same write succeeds.
    reopened = client.post(f"/accounts/{seeded['checking']}/reopen")
    assert reopened.status_code == 200
    assert reopened.json()["closed_at"] is None
    ok = client.post(
        "/transactions",
        json={
            "account": seeded["checking"],
            "category": seeded["dining"],
            "amount": "-3.00",
            "date": today().isoformat(),
        },
    )
    assert ok.status_code == 201, ok.text


def test_close_result_and_audit_event(
    seeded: dict[str, str], client: TestClient, db_session: Session
) -> None:
    _post_balance(client, seeded["checking"], seeded["dining"], "-20.00")
    resp = client.post(
        f"/accounts/{seeded['checking']}/close",
        json={"adjustment_category": "expenses.adjustments"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["closed_at"] is not None
    assert body["adjustment_tx_id"] is not None
    # account.close audit + account.closed event both landed.
    close_audit = db_session.execute(
        select(AuditLog).where(
            AuditLog.action == "account.close",
            AuditLog.entity_id == uuid.UUID(seeded["checking"]),
        )
    ).scalar_one()
    assert close_audit.before_after["after"]["unmapped"] is False
    from purser.models import Event

    event = db_session.execute(
        select(Event).where(
            Event.type == "account.closed", Event.entity_id == uuid.UUID(seeded["checking"])
        )
    ).scalar_one()
    assert event.payload["path"] == "assets.checking"


def test_already_closed_and_reopen_open_errors(seeded: dict[str, str], client: TestClient) -> None:
    assert (
        client.post(f"/accounts/{seeded['checking']}/close", json={}).status_code
        == 200  # zero balance -> no adjustment needed
    )
    # Second close: 422.
    assert client.post(f"/accounts/{seeded['checking']}/close", json={}).status_code == 422
    # Reopen an open account (savings) -> 422.
    assert client.post(f"/accounts/{seeded['savings']}/reopen").status_code == 422
