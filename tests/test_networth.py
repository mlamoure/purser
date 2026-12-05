"""Net worth engine: postings + snapshots, consistent at any T."""

import base64
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import today


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    ids: dict[str, str] = {}
    for name, type_, path in [
        ("Checking", "checking", "assets.checking"),
        ("Brokerage", "brokerage", "assets.brokerage"),
        ("House", "property", "assets.house"),
        ("Mortgage", "loan", "liabilities.mortgage"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        ids[path] = resp.json()["id"]
    admin_client.post(
        "/categories",
        json={"name": "Salary", "type": "category_income", "path": "income.salary"},
    )
    return ids


def _income(client: TestClient, amount: str, on: date) -> None:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "income.salary",
            "amount": amount,
            "date": on.isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text


class TestNetWorthEngine:
    def test_historical_dates_are_consistent(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        _income(client, "1000.00", today() - timedelta(days=10))
        _income(client, "500.00", today() - timedelta(days=5))

        def nw(as_of: date) -> Decimal:
            resp = client.get("/networth", params={"as_of": as_of.isoformat()})
            return Decimal(resp.json()["net_worth"])

        assert nw(today() - timedelta(days=11)) == Decimal("0")
        assert nw(today() - timedelta(days=7)) == Decimal("1000.00")
        assert nw(today()) == Decimal("1500.00")
        # Re-query: identical (deterministic, no drift).
        assert nw(today() - timedelta(days=7)) == Decimal("1000.00")

    def test_property_and_loan_ledgers_shape_net_worth(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        _income(client, "1000.00", today() - timedelta(days=10))
        house = seeded["assets.house"]
        mortgage = seeded["liabilities.mortgage"]
        # A hand-valued asset is a ledger (decision 113): its value is set by
        # a reconcile and moved by value changes.
        r = client.post(
            f"/accounts/{house}/reconcile",
            json={
                "as_of": (today() - timedelta(days=30)).isoformat(),
                "statement_balance": "400000.00",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["category"] == "equity.revaluation"
        # So is a loan (decision 190): the lender's figure, owed positive.
        r = client.post(
            f"/accounts/{mortgage}/reconcile",
            json={
                "as_of": (today() - timedelta(days=30)).isoformat(),
                "statement_balance": "250000.00",
            },
        )
        assert r.status_code == 200, r.text
        result = client.get("/networth").json()
        assert Decimal(result["net_worth"]) == Decimal("151000.00")
        assert Decimal(result["assets"]) == Decimal("401000.00")
        assert Decimal(result["liabilities"]) == Decimal("250000.00")
        methods = {b["path"]: b["method"] for b in result["breakdown"]}
        assert methods["assets.house"] == "postings"
        assert methods["liabilities.mortgage"] == "postings"

        # A change in value moves the series from its date forward only.
        r = client.post(
            f"/accounts/{house}/value-changes",
            json={"as_of": today().isoformat(), "amount": "25000.00"},
        )
        assert r.status_code == 201, r.text
        now = client.get("/networth").json()
        assert Decimal(now["net_worth"]) == Decimal("176000.00")
        past = client.get(
            "/networth", params={"as_of": (today() - timedelta(days=1)).isoformat()}
        ).json()
        assert Decimal(past["net_worth"]) == Decimal("151000.00")

    def test_series_and_materialization(self, seeded: dict[str, str], client: TestClient) -> None:
        _income(client, "1000.00", today() - timedelta(days=3))
        series = client.get(
            "/networth/series",
            params={
                "start": (today() - timedelta(days=4)).isoformat(),
                "end": today().isoformat(),
            },
        ).json()
        assert len(series) == 5
        assert Decimal(series[0]["net_worth"]) == Decimal("0")
        assert Decimal(series[-1]["net_worth"]) == Decimal("1000.00")

        resp = client.post(
            "/networth/materialize",
            params={
                "start": (today() - timedelta(days=4)).isoformat(),
                "end": today().isoformat(),
            },
        )
        assert resp.status_code == 200
        assert resp.json()["days_materialized"] == 5
        # Idempotent upsert.
        assert (
            client.post(
                "/networth/materialize",
                params={
                    "start": (today() - timedelta(days=4)).isoformat(),
                    "end": today().isoformat(),
                },
            ).json()["days_materialized"]
            == 5
        )


class TestHoldingsViaFeed:
    def test_brokerage_holdings_visible_with_cost_basis_and_market_value(
        self,
        seeded: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Encryption key comes suite-wide from conftest (required at startup).
        payload = {
            "errors": [],
            "accounts": [
                {
                    "id": "SF-BROKERAGE",
                    "name": "Example Brokerage",
                    "currency": "USD",
                    "balance": "1200.00",
                    "transactions": [],
                    "holdings": [
                        {
                            "symbol": "VTI",
                            "shares": "10.5",
                            "cost_basis": "2100.00",
                            "market_value": "2625.00",
                        },
                        {
                            "symbol": "BND",
                            "shares": "20",
                            "cost_basis": "1600.00",
                            "market_value": "1580.00",
                        },
                    ],
                }
            ],
        }
        access_url = "https://user:secret@bridge.example.com/simplefin"
        setup_token = base64.b64encode(
            b"https://bridge.example.com/simplefin/claim/TEST123"
        ).decode()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/claim/TEST123"):
                return httpx.Response(200, text=access_url)
            return httpx.Response(200, json=payload)

        transport = httpx.MockTransport(handler)
        real_client = httpx.Client

        def patched(*args: object, **kwargs: object) -> httpx.Client:
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(httpx, "Client", patched)

        conn = client.post("/connections", json={"setup_token": setup_token})
        connection_id = conn.json()["id"]
        client.post(
            f"/connections/{connection_id}/map",
            json={
                "external_id": "SF-BROKERAGE",
                "account_id": seeded["assets.brokerage"],
            },
        )
        sync = client.post(f"/connections/{connection_id}/sync").json()
        assert sync.get("holdings_snapshots", 0) == 2

        holdings = client.get("/holdings", params={"account": "assets.brokerage"}).json()
        by_symbol = {h["symbol"]: h for h in holdings}
        assert Decimal(by_symbol["VTI"]["cost_basis"]) == Decimal("2100.00")
        assert Decimal(by_symbol["VTI"]["market_value"]) == Decimal("2625.00")
        assert Decimal(by_symbol["BND"]["quantity"]) == Decimal("20")

        # Net worth includes brokerage holdings' market value.
        result = client.get("/networth").json()
        brokerage = next(b for b in result["breakdown"] if b["path"] == "assets.brokerage")
        assert Decimal(brokerage["value"]) == Decimal("4205.00")
        assert brokerage["method"] == "holdings"

        # Re-sync same payload: no duplicate snapshots.
        client.post(f"/connections/{connection_id}/sync")
        holdings2 = client.get("/holdings", params={"account": "assets.brokerage"}).json()
        assert len(holdings2) == 2


# --------------------------------------------------------------------------
# Issue #145 / decision 38: the watermark keeps stored days truthful
# --------------------------------------------------------------------------

import uuid  # noqa: E402

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from purser import assets, ledger, networth  # noqa: E402
from purser.core import ledger as core  # noqa: E402
from purser.db import get_sessionmaker  # noqa: E402
from purser.models import ApiToken, NetWorthDaily, User  # noqa: E402
from tests.conftest import reset_db  # noqa: E402


def _service_token(session: Session) -> ApiToken:
    suffix = uuid.uuid4().hex[:10]
    user = User(email=f"nw_{suffix}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id, name=f"tok_{suffix}", token_hash=uuid.uuid4().hex, scopes=["write"]
    )
    session.add(token)
    session.flush()
    return token


def _flat(session: Session, token: ApiToken, account, category, amount: str, on: date) -> None:
    ledger.create_flat_transaction(
        session,
        account_ref=str(account.id),
        category_ref=str(category.id),
        amount=Decimal(amount),
        date=on,
        payee_name="NW",
        description="nw row",
        requested_status=core.Status.POSTED,
        token=token,
    )


def _assert_stored_rows_match_live(session: Session) -> int:
    rows = session.execute(select(NetWorthDaily)).scalars().all()
    for row in rows:
        live = networth.net_worth_at(session, row.as_of)
        assert Decimal(row.net_worth) == live["net_worth"], row.as_of
        assert Decimal(row.assets) == live["assets"], row.as_of
        assert Decimal(row.liabilities) == live["liabilities"], row.as_of
    return len(rows)


class TestWatermarkRecompute:
    @settings(max_examples=8, deadline=None)
    @given(data=st.data())
    def test_stored_days_equal_live_after_any_backdated_mutations(
        self, migrated_engine: Engine, data: st.DataObject
    ) -> None:
        """The #145 property verbatim: after ANY random sequence of backdated
        mutations followed by a consumer run, every stored net_worth_daily row
        equals a live net_worth_at() of the same day."""
        reset_db(migrated_engine)
        with get_sessionmaker()() as session:
            token = _service_token(session)
            checking = ledger.create_account(
                session,
                name="NW Checking",
                type_="checking",
                path=f"assets.nw_{uuid.uuid4().hex[:8]}",
                actor_token_id=token.id,
            )
            house = ledger.create_account(
                session,
                name="NW House",
                type_="property",
                path=f"assets.house_{uuid.uuid4().hex[:8]}",
                actor_token_id=token.id,
            )
            loan = ledger.create_account(
                session,
                name="NW Loan",
                type_="loan",
                path=f"liabilities.loan_{uuid.uuid4().hex[:8]}",
                actor_token_id=token.id,
            )
            category = ledger.ensure_category_path(
                session, "income.nw_seed", actor_token_id=token.id
            )
            _flat(session, token, checking, category, "1000.00", today() - timedelta(days=45))
            _flat(session, token, checking, category, "250.00", today() - timedelta(days=20))
            session.commit()
        assert networth.consume_watermark() > 0  # stored range exists

        posted: list[uuid.UUID] = []
        with get_sessionmaker()() as session:
            token = session.execute(select(ApiToken)).scalars().first()
            assert token is not None
            checking_row = ledger.account_by_path(session, checking.path)
            house_row = ledger.account_by_path(session, house.path)
            loan_row = ledger.account_by_path(session, loan.path)
            category_row = ledger.account_by_path(session, "income.nw_seed")
            for _ in range(data.draw(st.integers(min_value=1, max_value=4), label="n_ops")):
                op = data.draw(
                    st.sampled_from(["flat", "loan_change", "value_change", "correct"]), label="op"
                )
                days = data.draw(st.integers(min_value=0, max_value=44), label="days")
                if op == "flat":
                    tx = ledger.create_flat_transaction(
                        session,
                        account_ref=str(checking_row.id),
                        category_ref=str(category_row.id),
                        amount=Decimal("77.77"),
                        date=today() - timedelta(days=days),
                        payee_name="Backdated",
                        description="backdated",
                        requested_status=core.Status.POSTED,
                        token=token,
                    )
                    posted.append(tx.id)
                elif op == "loan_change":
                    assets.record_value_change(
                        session,
                        account_ref=str(loan_row.id),
                        as_of=today() - timedelta(days=days),
                        amount=Decimal("-300.00") - days,
                        token=token,
                    )
                elif op == "value_change":
                    assets.record_value_change(
                        session,
                        account_ref=str(house_row.id),
                        as_of=today() - timedelta(days=days),
                        amount=Decimal("1000.00") + days,
                        token=token,
                    )
                elif op == "correct" and posted:
                    tx_id = posted.pop()
                    replacement = ledger.update_transaction(
                        session,
                        tx_id=tx_id,
                        token=token,
                        date=today() - timedelta(days=days),
                        amount=Decimal("-33.33"),
                    )
                    posted.append(replacement.id)
                session.commit()

        networth.consume_watermark()
        with get_sessionmaker()() as session:
            assert _assert_stored_rows_match_live(session) > 0
            assert (
                session.execute(
                    text("SELECT networth_dirty_from FROM balance_watermark")
                ).scalar_one_or_none()
                is None
            )

    def test_series_never_serves_stale_rows_while_dirty(self, migrated_engine: Engine) -> None:
        """Decision 38 staleness guard: between a backdated write and the next
        consumer run, series() computes the dirty range live instead of serving
        the stale stored rows."""
        reset_db(migrated_engine)
        with get_sessionmaker()() as session:
            token = _service_token(session)
            checking = ledger.create_account(
                session,
                name="Stale Checking",
                type_="checking",
                path=f"assets.stale_{uuid.uuid4().hex[:8]}",
                actor_token_id=token.id,
            )
            category = ledger.ensure_category_path(
                session, "income.stale_seed", actor_token_id=token.id
            )
            _flat(session, token, checking, category, "100.00", today() - timedelta(days=10))
            session.commit()
        networth.consume_watermark()

        with get_sessionmaker()() as session:
            token = session.execute(select(ApiToken)).scalars().first()
            checking_row = ledger.account_by_path(session, checking.path)
            category_row = ledger.account_by_path(session, "income.stale_seed")
            _flat(session, token, checking_row, category_row, "50.00", today() - timedelta(days=5))
            session.commit()
            # No consumer has run: stored rows >= 5d ago are stale, and the
            # guard must serve live values for them.
            rows = networth.series(session, start=today() - timedelta(days=6), end=today())
            by_day = {r["as_of"]: r["net_worth"] for r in rows}
            assert by_day[today() - timedelta(days=5)] == Decimal("150.00")
            assert by_day[today()] == Decimal("150.00")
            # The stored row itself is still the stale value until consumed.
            stored = session.execute(
                select(NetWorthDaily).where(NetWorthDaily.as_of == today() - timedelta(days=5))
            ).scalar_one()
            assert Decimal(stored.net_worth) == Decimal("100.00")

        networth.consume_watermark()
        with get_sessionmaker()() as session:
            _assert_stored_rows_match_live(session)

    def test_csv_import_self_heals_history(self, migrated_engine: Engine) -> None:
        """The #143 regression shape: a historical CSV import + one consumer
        run leaves no stale stored day — no manual re-materialization."""
        from purser import qif_import

        reset_db(migrated_engine)
        d_hist = today() - timedelta(days=30)
        with get_sessionmaker()() as session:
            token = _service_token(session)
            checking = ledger.create_account(
                session,
                name="Import Checking",
                type_="checking",
                path=f"assets.imp_{uuid.uuid4().hex[:8]}",
                actor_token_id=token.id,
            )
            category = ledger.ensure_category_path(
                session, "income.imp_seed", actor_token_id=token.id
            )
            _flat(session, token, checking, category, "10.00", today() - timedelta(days=3))
            session.commit()
        networth.consume_watermark()

        with get_sessionmaker()() as session:
            csv_content = (
                f"Date,Payee,Amount,Account\n{d_hist.isoformat()},History Payee,123.45,Old\n"
            )
            qif_import.import_qif(
                session,
                content=csv_content,
                account_map={"Old": checking.path},
                fmt="csv",
                token=None,
            )
            session.commit()
        networth.consume_watermark()
        with get_sessionmaker()() as session:
            _assert_stored_rows_match_live(session)
            stored = session.execute(
                select(NetWorthDaily).where(NetWorthDaily.as_of == d_hist)
            ).scalar_one()
            assert Decimal(stored.net_worth) == Decimal("123.45")


class TestManualHoldings:
    """A manual brokerage account reports postings + the market value of its
    positions on every account surface and in net worth, and a backdated
    set_quantity heals net_worth_daily through the watermark alone."""

    @pytest.fixture
    def broker(self, admin_client: TestClient) -> dict[str, str]:
        resp = admin_client.post(
            "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"}
        )
        account_id = resp.json()["id"]
        assert (
            admin_client.patch(
                f"/accounts/{account_id}", json={"holdings_source": "manual"}
            ).status_code
            == 200
        )
        admin_client.post(
            "/categories",
            json={"name": "Fees", "type": "category_expense", "path": "expenses.fees"},
        )
        # Cash that left the account: the shape of a cash sweep that only
        # ever saw disbursements.
        resp = admin_client.post(
            "/transactions",
            json={
                "account": "assets.broker",
                "category": "expenses.fees",
                "amount": "-100.00",
                "date": (today() - timedelta(days=20)).isoformat(),
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        symbol = f"N{uuid.uuid4().hex[:7].upper()}"
        resp = admin_client.post(
            "/prices",
            json={
                "symbol": symbol,
                "date": (today() - timedelta(days=30)).isoformat(),
                "close": "50",
            },
        )
        assert resp.status_code == 200, resp.text
        resp = admin_client.post(
            f"/accounts/{account_id}/positions",
            json={
                "symbol": symbol,
                "quantity": "10",
                "as_of": (today() - timedelta(days=5)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        return {"account": account_id, "symbol": symbol, "position": resp.json()["id"]}

    def test_every_surface_reports_postings_plus_holdings(
        self, broker: dict[str, str], admin_client: TestClient
    ) -> None:
        single = admin_client.get(f"/accounts/{broker['account']}").json()
        assert single["balance_method"] == "postings+holdings"
        assert Decimal(single["balance"]) == Decimal("400.00")  # -100 cash + 10 x 50
        assert Decimal(single["postings_balance"]) == Decimal("-100.00")
        assert single["balance_as_of"] == (today() - timedelta(days=5)).isoformat()

        listed = {
            a["path"]: a
            for a in admin_client.get("/accounts", params={"include_balances": True}).json()
        }
        assert Decimal(listed["assets.broker"]["balance"]) == Decimal("400.00")

        point = admin_client.get(f"/accounts/{broker['account']}/balance").json()
        assert point["method"] == "postings+holdings" and Decimal(point["balance"]) == Decimal(
            "400.00"
        )
        entry = next(
            b
            for b in admin_client.get("/networth").json()["breakdown"]
            if b["path"] == "assets.broker"
        )
        assert entry["method"] == "postings+holdings" and Decimal(entry["value"]) == Decimal(
            "400.00"
        )
        # Before the first manual row the account has only its cash.
        before = admin_client.get(
            "/networth", params={"as_of": (today() - timedelta(days=6)).isoformat()}
        ).json()
        entry = next(b for b in before["breakdown"] if b["path"] == "assets.broker")
        assert Decimal(entry["value"]) == Decimal("-100.00")

    def test_backdated_set_quantity_heals_net_worth_daily(
        self, broker: dict[str, str], admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        # Materialize the last two weeks, then clear the cursor.
        assert networth.consume_watermark() >= 0
        with get_sessionmaker()() as session:
            for offset in range(15):
                networth.materialize_day(session, today() - timedelta(days=offset))
            session.execute(text("UPDATE balance_watermark SET networth_dirty_from = NULL"))
            session.commit()
        backdated = today() - timedelta(days=12)
        resp = admin_client.post(
            f"/positions/{broker['position']}/events",
            json={"kind": "set_quantity", "occurred_on": backdated.isoformat(), "quantity": "4"},
        )
        assert resp.status_code == 201, resp.text
        # The TestClient ran the post-commit kick; the cursor is consumed and
        # the stored days now include the backdated shares.
        with get_sessionmaker()() as session:
            cursor = session.execute(
                text("SELECT networth_dirty_from FROM balance_watermark")
            ).scalar()
            assert cursor is None
            stored = {
                row.as_of: Decimal(row.net_worth)
                for row in session.execute(
                    select(NetWorthDaily).where(NetWorthDaily.as_of >= backdated)
                ).scalars()
            }
        live = Decimal(
            admin_client.get("/networth", params={"as_of": backdated.isoformat()}).json()[
                "net_worth"
            ]
        )
        assert stored[backdated] == live
        # 4 shares x 50 counted from the backdated day; the later set_quantity
        # (10 shares) still holds from its own date.
        broker_value = next(
            b
            for b in admin_client.get(
                "/networth", params={"as_of": (backdated + timedelta(days=1)).isoformat()}
            ).json()["breakdown"]
            if b["path"] == "assets.broker"
        )
        assert Decimal(broker_value["value"]) == Decimal("100.00")  # -100 + 4 x 50
        assert stored[today()] == Decimal(admin_client.get("/networth").json()["net_worth"])
