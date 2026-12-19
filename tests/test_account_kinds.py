"""An investment account's kind, group and tax type (#1343, decision 336),
and holdings_source on create (#842 item 2): defaults from the kind, the
person's own group or tax type, brokerage accounts only, write scope, the
audit row, the MCP tools and the upgrade of existing accounts. Synthetic
data only."""

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from purser import db
from purser.models import AuditLog
from tests.conftest import TEST_ENCRYPTION_KEY
from tests.test_mcp import LiveServer, _mcp_call


def _headers(client: TestClient, scopes: list[str]) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": "-".join(scopes), "scopes": scopes})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _create(client: TestClient, **body: object) -> dict:
    resp = client.post("/accounts", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _attrs(account: dict) -> tuple[str | None, str | None, str | None]:
    return account["investment_kind"], account["investment_group"], account["tax_treatment"]


def test_a_brokerage_account_starts_from_its_kind(admin_client: TestClient) -> None:
    plain = _create(admin_client, name="Taxable", type="brokerage", path="assets.taxable")
    assert _attrs(plain) == ("brokerage", "brokerage", "taxable")
    roth = _create(
        admin_client, name="Roth", type="brokerage", path="assets.roth", investment_kind="roth_ira"
    )
    assert _attrs(roth) == ("roth_ira", "retirement", "tax_free")
    # The person's own group wins over the kind's, and the tax type still
    # comes from the kind.
    hsa = _create(
        admin_client,
        name="Health",
        type="brokerage",
        path="assets.health",
        investment_kind="hsa",
        investment_group="retirement",
    )
    assert _attrs(hsa) == ("hsa", "retirement", "tax_free")
    checking = _create(admin_client, name="Checking", type="checking", path="assets.checking")
    assert _attrs(checking) == (None, None, None)
    listed = {a["path"]: a for a in admin_client.get("/accounts").json()}
    assert _attrs(listed["assets.roth"]) == ("roth_ira", "retirement", "tax_free")
    assert _attrs(admin_client.get(f"/accounts/{hsa['id']}").json()) == (
        "hsa",
        "retirement",
        "tax_free",
    )


def test_only_brokerage_accounts_take_them(admin_client: TestClient) -> None:
    resp = admin_client.post(
        "/accounts",
        json={"name": "Checking", "type": "checking", "investment_kind": "roth_ira"},
    )
    assert resp.status_code == 422 and "brokerage" in resp.text
    resp = admin_client.post(
        "/accounts", json={"name": "Cash", "type": "cash", "holdings_source": "manual"}
    )
    assert resp.status_code == 422 and "brokerage" in resp.text
    checking = _create(admin_client, name="Checking", type="checking", path="assets.checking")
    resp = admin_client.patch(f"/accounts/{checking['id']}", json={"tax_treatment": "tax_free"})
    assert resp.status_code == 422
    resp = admin_client.post(
        "/accounts", json={"name": "Odd", "type": "brokerage", "investment_kind": "pension"}
    )
    assert resp.status_code == 422


def test_a_new_kind_fills_group_and_tax_type_unless_sent(admin_client: TestClient) -> None:
    writer = _headers(admin_client, ["read", "write"])
    reader = _headers(admin_client, ["read"])
    account = _create(admin_client, name="Old plan", type="brokerage", path="assets.old_plan")
    url = f"/accounts/{account['id']}"
    assert (
        admin_client.patch(url, json={"investment_kind": "401k"}, headers=reader).status_code == 403
    )
    resp = admin_client.patch(url, json={"investment_kind": "401k"}, headers=writer)
    assert resp.status_code == 200, resp.text
    assert _attrs(resp.json()) == ("401k", "retirement", "tax_deferred")
    # The tax type alone: the kind and group stay.
    resp = admin_client.patch(url, json={"tax_treatment": "taxable"}, headers=writer)
    assert _attrs(resp.json()) == ("401k", "retirement", "taxable")
    # A kind with its group in one request: the group sent, the kind's tax type.
    resp = admin_client.patch(
        url, json={"investment_kind": "roth_401k", "investment_group": "other"}, headers=writer
    )
    assert _attrs(resp.json()) == ("roth_401k", "other", "tax_free")
    # A rename leaves them alone.
    resp = admin_client.patch(url, json={"name": "Former employer plan"}, headers=writer)
    assert _attrs(resp.json()) == ("roth_401k", "other", "tax_free")
    with db.get_sessionmaker()() as s:
        rows = [
            r.before_after
            for r in s.execute(
                select(AuditLog)
                .where(AuditLog.action == "account.update")
                .order_by(AuditLog.at, AuditLog.seq)
            ).scalars()
        ]
    first = rows[0]
    assert first["before"]["investment_kind"] == "brokerage"
    assert first["after"]["investment_kind"] == "401k"
    assert first["after"]["tax_treatment"] == "tax_deferred"


def test_create_takes_holdings_source_in_one_audit_row(admin_client: TestClient) -> None:
    writer = _headers(admin_client, ["read", "write"])
    resp = admin_client.post(
        "/accounts",
        json={
            "name": "Hand-tracked",
            "type": "brokerage",
            "path": "assets.hand",
            "holdings_source": "manual",
        },
        headers=writer,
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()
    assert account["holdings_source"] == "manual" and account["balance_true_up"] is False
    # Positions may be entered at once, with no second call.
    resp = admin_client.post(
        f"/accounts/{account['id']}/positions", json={"symbol": "SYNT", "quantity": "3"}
    )
    assert resp.status_code in (200, 201), resp.text
    with db.get_sessionmaker()() as s:
        rows = list(
            s.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == account["id"],
                    AuditLog.action.in_(("account.create", "account.update")),
                )
            ).scalars()
        )
    assert [r.action for r in rows] == ["account.create"]
    assert rows[0].before_after["after"]["holdings_source"] == "manual"


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def test_mcp_sets_and_lists_them(live_server: LiveServer, admin_client: TestClient) -> None:
    _create(admin_client, name="Rollover", type="brokerage", path="assets.rollover")
    _create(admin_client, name="Checking", type="checking", path="assets.checking")
    token = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
    updated, listing, refused = _mcp_call(
        live_server.url,
        token.json()["token"],
        [
            (
                "update_account",
                {"account": "assets.rollover", "investment_kind": "traditional_ira"},
            ),
            ("list_accounts", {"include_balances": False}),
            ("update_account", {"account": "assets.checking", "investment_kind": "hsa"}),
        ],
    )
    assert (
        updated["investment_kind"],
        updated["investment_group"],
        updated["tax_treatment"],
    ) == ("traditional_ira", "retirement", "tax_deferred")
    rows = {a["path"]: a for a in listing["result"]}
    assert rows["assets.rollover"]["investment_group"] == "retirement"
    assert "investment_kind" not in rows["assets.checking"]
    assert "error" in refused and "brokerage" in refused["error"]


@pytest.fixture
def scratch_db(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Config, sa.Engine]]:
    """A scratch database in the session's Postgres, so the suite's migrated
    database is never touched."""
    from purser.config import get_settings

    monkeypatch.setenv("PURSER_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)
    get_settings.cache_clear()
    name = "purser_upgrade_investment_kinds"
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        conn.execute(sa.text(f"CREATE DATABASE {name}"))
    admin.dispose()
    url = database_url.rsplit("/", 1)[0] + f"/{name}"
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    engine = sa.create_engine(url)
    try:
        yield cfg, engine
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_the_upgrade_makes_existing_brokerage_accounts_brokerage_and_taxable(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0119")
    with engine.begin() as conn:
        conn.execute(
            sa.text("""
            INSERT INTO accounts (name, type, path)
            VALUES ('Example Brokerage', 'brokerage', 'assets.brokerage'),
                   ('Example Checking', 'checking', 'assets.checking')
        """)
        )
    command.upgrade(cfg, "0126")
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text("""
            SELECT type, investment_kind, investment_group, tax_treatment FROM accounts
            WHERE path IN ('assets.brokerage', 'assets.checking') ORDER BY path
        """)
        ).all()
    assert rows == [
        ("brokerage", "brokerage", "brokerage", "taxable"),
        ("checking", None, None, None),
    ]
    # Every brokerage account has all three, and nothing else has any.
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path) "
                "VALUES ('Bare', 'brokerage', 'assets.bare')"
            )
        )
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path, investment_kind, investment_group, "
                "tax_treatment) VALUES ('Odd', 'savings', 'assets.odd', 'hsa', 'other', "
                "'tax_free')"
            )
        )
    command.downgrade(cfg, "0119")
    command.upgrade(cfg, "0126")


def test_the_downgrade_refuses_a_lot_whose_name_stands_apart_from_its_identity(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """A person named a lot that has no capture identity (decision 337): the
    older pair constraint cannot hold it, so the downgrade refuses."""
    cfg, engine = scratch_db
    command.upgrade(cfg, "0126")
    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path, holdings_source, investment_kind, "
                "investment_group, tax_treatment) VALUES ('Plan', 'brokerage', 'assets.plan', "
                "'manual', 'brokerage', 'brokerage', 'taxable') RETURNING id"
            )
        ).scalar_one()
        position = conn.execute(
            sa.text(
                "INSERT INTO positions (account_id, symbol, opened_on) "
                "VALUES (:a, 'SYNT', '2026-01-05') RETURNING id"
            ),
            {"a": account},
        ).scalar_one()
        buy = conn.execute(
            sa.text(
                "INSERT INTO position_events (position_id, occurred_on, kind, quantity, origin) "
                "VALUES (:p, '2026-01-05', 'buy', 4, 'agent') RETURNING id"
            ),
            {"p": position},
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO lots (position_id, acquired_on, effective_on, quantity, acquisition, "
                "ordinal, opened_by_event_id, origin, plan_enc, plan_set_by_person) VALUES "
                "(:p, '2026-01-05', '2026-01-05', 4, 'buy', 1, :e, 'agent', '\\x01', true)"
            ),
            {"p": position, "e": buy},
        )
    with pytest.raises(sa.exc.ProgrammingError, match="restore a pre-0126 backup"):
        command.downgrade(cfg, "0119")
