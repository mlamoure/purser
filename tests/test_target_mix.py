"""A target asset mix per scope (#1347, decision 373): ``target_mixes``, one
row for all investment accounts, an account group or one investment account,
written by ``allocation.set_target`` through ``PUT
/investments/allocation/target`` and MCP ``set_target_mix``.

The drift the mix read shows from it is tested in tests/test_allocation.py.
Synthetic accounts and percentages; Decimal (as strings) throughout.
"""

import os
import threading
import time
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import purser.config
from purser import db, ledger
from purser.investments import allocation
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import ENTITY_TOPICS, HOLDINGS
from purser.models import Account, AuditLog, TargetMix
from tests.conftest import TEST_ENCRYPTION_KEY, today
from tests.test_mcp import LiveServer, _mcp_call

D = Decimal
SIXTY_FORTY = {"us_stocks": D("60"), "bonds": D("40")}


def _brokerage(session: Session, name: str = "Index Brokerage", **extra: Any) -> Account:
    account = ledger.create_account(
        session,
        name=name,
        type_="brokerage",
        path=f"assets.target_{uuid.uuid4().hex[:8]}",
        holdings_source="manual",
        actor_token_id=None,
        **extra,
    )
    session.flush()
    return account


def _rows(session: Session) -> list[TargetMix]:
    return list(session.execute(select(TargetMix)).scalars())


def _audits() -> list[dict[str, Any]]:
    with db.get_sessionmaker()() as session:
        return [
            a.before_after or {}
            for a in session.execute(
                select(AuditLog)
                .where(AuditLog.action == "allocation.target_mix")
                .order_by(AuditLog.seq)
            ).scalars()
        ]


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


# ---------------------------------------------------------------------------
# The rules: decision 348's, a scope's
# ---------------------------------------------------------------------------


class TestTheRules:
    @pytest.mark.parametrize(
        ("mix", "message"),
        [
            ({"us_stocks": "60", "bonds": "38.5"}, "the shares add up to 98.5%, not 100%"),
            ({"us_stocks": "110", "bonds": "-10"}, "share must be between 0 and 100"),
            ({"us_stocks": "60.00001", "bonds": "39.99999"}, "more than 4 decimal places"),
        ],
    )
    def test_a_mix_that_breaks_a_rule_is_refused(
        self, session: Session, mix: dict[str, str], message: str
    ) -> None:
        with pytest.raises(LedgerError, match=message):
            allocation.set_target(session, mix=allocation.parse(mix), token=None)
        assert _rows(session) == []

    def test_exactly_100_from_strings(self, session: Session) -> None:
        row = allocation.set_target(
            session,
            mix=allocation.parse(
                {"us_stocks": "33.3333", "international_stocks": "33.3333", "bonds": "33.3334"}
            ),
            token=None,
        )
        assert row is not None
        assert allocation.view(row) == {
            "us_stocks": "33.3333",
            "international_stocks": "33.3333",
            "bonds": "33.3334",
        }
        assert row.origin == "manual"

    def test_all_group_and_account_are_separate_rows(self, session: Session) -> None:
        account = _brokerage(session)
        allocation.set_target(session, mix=SIXTY_FORTY, token=None)
        allocation.set_target(session, group="retirement", mix={"bonds": D(100)}, token=None)
        allocation.set_target(session, account_id=account.id, mix={"cash": D(100)}, token=None)
        session.commit()
        scopes = {(r.account_id, r.investment_group): allocation.view(r) for r in _rows(session)}
        assert scopes == {
            (None, None): {"us_stocks": "60.0000", "bonds": "40.0000"},
            (None, "retirement"): {"bonds": "100.0000"},
            (account.id, None): {"cash": "100.0000"},
        }
        assert allocation.target_of(session, group="brokerage") is None

    def test_a_second_write_updates_the_scope(self, session: Session) -> None:
        allocation.set_target(session, group="brokerage", mix=SIXTY_FORTY, token=None)
        allocation.set_target(
            session, group="brokerage", mix={"us_stocks": D(70), "bonds": D(30)}, token=None
        )
        session.commit()
        (row,) = _rows(session)
        assert allocation.view(row) == {"us_stocks": "70.0000", "bonds": "30.0000"}

    def test_none_clears_it(self, session: Session) -> None:
        allocation.set_target(session, mix=SIXTY_FORTY, token=None)
        assert allocation.set_target(session, mix=None, token=None) is None
        session.commit()
        assert _rows(session) == []

    def test_an_account_and_a_group_together_are_refused(self, session: Session) -> None:
        account = _brokerage(session)
        with pytest.raises(LedgerError, match="an account is its own scope"):
            allocation.set_target(
                session, account_id=account.id, group="brokerage", mix=SIXTY_FORTY, token=None
            )

    def test_an_unknown_group_is_refused(self, session: Session) -> None:
        with pytest.raises(LedgerError, match="group must be one of"):
            allocation.set_target(session, group="taxable", mix=SIXTY_FORTY, token=None)

    def test_an_unknown_account_is_not_found(self, session: Session) -> None:
        with pytest.raises(NotFoundError):
            allocation.set_target(session, account_id=uuid.uuid4(), mix=SIXTY_FORTY, token=None)

    def test_a_checking_account_is_refused(self, session: Session) -> None:
        checking = ledger.create_account(
            session,
            name="Checking",
            type_="checking",
            path=f"assets.checking_{uuid.uuid4().hex[:8]}",
            actor_token_id=None,
        )
        session.flush()
        with pytest.raises(LedgerError, match="not an investment account"):
            allocation.set_target(session, account_id=checking.id, mix=SIXTY_FORTY, token=None)

    def test_a_closed_accounts_target_is_kept_and_read_only(self, session: Session) -> None:
        account = _brokerage(session)
        allocation.set_target(session, account_id=account.id, mix=SIXTY_FORTY, token=None)
        session.commit()
        ledger.close_account(
            session, account_id=account.id, adjustment_category=None, token=None, closed_on=today()
        )
        session.commit()
        with pytest.raises(LedgerError, match="is closed"):
            allocation.set_target(session, account_id=account.id, mix=None, token=None)
        session.rollback()
        found = allocation.target_of(session, account_id=account.id)
        assert found is not None and found.weights["us_stocks"] == D(60)
        assert allocation.mix(session, account_id=account.id).target == found


# ---------------------------------------------------------------------------
# The audit and the live notice
# ---------------------------------------------------------------------------


def test_each_write_is_one_audit_row_and_none_when_unchanged(session: Session) -> None:
    allocation.set_target(session, group="other", mix=SIXTY_FORTY, token=None)
    allocation.set_target(session, group="other", mix=SIXTY_FORTY, token=None)  # unchanged
    allocation.set_target(session, group="other", mix={"cash": D(100)}, token=None)
    allocation.set_target(session, group="other", mix=None, token=None)
    allocation.set_target(session, group="other", mix=None, token=None)  # nothing to clear
    session.commit()
    sixty_forty = {
        "scope": "group:other",
        "mix": {"us_stocks": "60.0000", "bonds": "40.0000"},
        "origin": "manual",
    }
    cash = {"scope": "group:other", "mix": {"cash": "100.0000"}, "origin": "manual"}
    assert [(a["before"], a["after"]) for a in _audits()] == [
        (None, sixty_forty),
        (sixty_forty, cash),
        (cash, None),
    ]
    entity = session.execute(
        select(AuditLog.entity_type).where(AuditLog.action == "allocation.target_mix").limit(1)
    ).scalar_one()
    assert entity == "target_mix"
    assert HOLDINGS in ENTITY_TOPICS[entity]


def test_a_write_drops_the_requests_mix_reads(session: Session) -> None:
    session.info[allocation.MIX_READS] = {"stale": object()}
    allocation.set_target(session, mix=SIXTY_FORTY, token=None)
    assert allocation.MIX_READS not in session.info


def test_the_index_refuses_a_second_row_for_a_scope(migrated_engine: Engine) -> None:
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM target_mixes"))
        conn.execute(
            text(
                "INSERT INTO target_mixes (investment_group, cash, origin)"
                " VALUES ('other', 100, 'manual')"
            )
        )
    with pytest.raises(IntegrityError), migrated_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO target_mixes (investment_group, bonds, origin)"
                " VALUES ('other', 100, 'agent')"
            )
        )
    with pytest.raises(IntegrityError), migrated_engine.begin() as conn:
        conn.execute(text("INSERT INTO target_mixes (cash, origin) VALUES (99, 'manual')"))
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM target_mixes"))


def test_two_first_writes_to_a_scope_run_one_after_the_other(admin_client: TestClient) -> None:
    """The per-scope advisory lock: the second write waits for the first to
    commit, then replaces it, so its audit row's ``before`` is the first's
    ``after`` (decision 373; the unique index is only the backstop)."""
    maker = db.get_sessionmaker()
    first = maker()
    allocation.set_target(first, group="retirement", mix=SIXTY_FORTY, token=None)
    errors: list[BaseException] = []

    def second() -> None:
        try:
            with maker() as other:
                allocation.set_target(
                    other,
                    group="retirement",
                    mix={"us_stocks": D(70), "bonds": D(30)},
                    token=None,
                )
                other.commit()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    worker = threading.Thread(target=second)
    worker.start()
    waiting = False
    with maker() as probe:
        for _ in range(100):
            waiting = bool(
                probe.execute(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                    )
                ).scalar_one()
            )
            probe.rollback()
            if waiting:
                break
            time.sleep(0.05)
    assert waiting, "the second write did not wait on the scope's lock"
    first.commit()
    first.close()
    worker.join(timeout=10)
    assert not errors, errors
    with maker() as check:
        (row,) = _rows(check)
        assert allocation.view(row) == {"us_stocks": "70.0000", "bonds": "30.0000"}
    audits = _audits()
    assert len(audits) == 2
    assert audits[0]["before"] is None
    assert audits[1]["before"] == audits[0]["after"]
    assert audits[1]["after"]["mix"] == {"us_stocks": "70.0000", "bonds": "30.0000"}


# ---------------------------------------------------------------------------
# REST: PUT /investments/allocation/target
# ---------------------------------------------------------------------------


def _put(client: TestClient, body: dict[str, Any], **kwargs: Any) -> Any:
    return client.put("/investments/allocation/target", json=body, **kwargs)


def test_rest_sets_reads_and_clears_a_target(admin_client: TestClient) -> None:
    resp = _put(admin_client, {"group": "brokerage", "mix": {"us_stocks": "60", "bonds": "40"}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["account_id"] is None and body["group"] == "brokerage"
    assert body["mix"] == {"us_stocks": "60.0000", "bonds": "40.0000"}
    assert body["origin"] == "manual" and body["updated_at"]
    cleared = _put(admin_client, {"group": "brokerage", "mix": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {
        "account_id": None,
        "group": "brokerage",
        "mix": None,
        "origin": None,
        "updated_at": None,
    }


def test_rest_refuses_what_the_service_refuses(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        account = _brokerage(s)
        checking = ledger.create_account(
            s,
            name="Checking",
            type_="checking",
            path=f"assets.checking_{uuid.uuid4().hex[:8]}",
            actor_token_id=None,
        )
        s.commit()
        account_id, checking_id = str(account.id), str(checking.id)
    mix = {"us_stocks": "60", "bonds": "40"}
    both = _put(admin_client, {"account_id": account_id, "group": "brokerage", "mix": mix})
    assert both.status_code == 422
    assert _put(admin_client, {"account_id": checking_id, "mix": mix}).status_code == 422
    assert _put(admin_client, {"account_id": str(uuid.uuid4()), "mix": mix}).status_code == 404
    short = _put(admin_client, {"mix": {"us_stocks": "60", "bonds": "38.5"}})
    assert short.status_code == 422
    assert "98.5%" in short.json()["detail"]
    assert _put(admin_client, {"mix": {"stocks": "100"}}).status_code == 422
    assert _put(admin_client, {"account_id": account_id, "mix": mix}).status_code == 200


def test_rest_needs_write_scope_and_an_agent_token_is_the_agents(
    admin_client: TestClient,
) -> None:
    reader = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()
    writer = admin_client.post(
        "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
    ).json()
    body = {"mix": {"us_stocks": "60", "bonds": "40"}}
    denied = _put(admin_client, body, headers={"Authorization": f"Bearer {reader['token']}"})
    assert denied.status_code == 403
    done = _put(admin_client, body, headers={"Authorization": f"Bearer {writer['token']}"})
    assert done.status_code == 200, done.text
    assert done.json()["origin"] == "agent"


# ---------------------------------------------------------------------------
# MCP: set_target_mix
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def test_the_agent_sets_and_clears_a_target(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    with db.get_sessionmaker()() as s:
        account = _brokerage(s)
        s.commit()
        path = str(account.path)
    writer = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
    token = str(writer.json()["token"])
    set_, short, cleared, all_ = _mcp_call(
        live_server.url,
        token,
        [
            ("set_target_mix", {"account": path, "mix": {"us_stocks": "60", "bonds": "40"}}),
            ("set_target_mix", {"mix": {"us_stocks": "60"}}),
            ("set_target_mix", {"account": path, "mix": {}}),
            ("set_target_mix", {"mix": {"bonds": "100"}}),
        ],
    )
    assert set_["scope"] == f"account:{account.id}"
    assert set_["mix"] == {"us_stocks": "60.0000", "bonds": "40.0000"}
    assert set_["origin"] == "agent"
    assert "the shares add up to 60%, not 100%" in short["error"]
    assert cleared["mix"] is None and cleared["origin"] is None
    assert all_["scope"] == "all" and all_["mix"] == {"bonds": "100.0000"}
    with db.get_sessionmaker()() as s:
        (row,) = _rows(s)
        assert row.account_id is None and row.investment_group is None


def test_a_read_token_cannot_set_a_target(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    reader = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
    (answer,) = _mcp_call(
        live_server.url,
        str(reader.json()["token"]),
        [("set_target_mix", {"mix": {"bonds": "100"}})],
    )
    assert "error" in answer
    with db.get_sessionmaker()() as s:
        assert _rows(s) == []


# ---------------------------------------------------------------------------
# Migration 0132
# ---------------------------------------------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_target WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_target"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_target"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def test_migration_0132_adds_and_drops_the_table(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0132")
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO target_mixes (us_stocks, bonds, origin) VALUES (60, 40, 'manual')")
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO target_mixes (investment_group, cash, origin)"
                " VALUES ('taxable', 100, 'manual')"
            )
        )
    command.downgrade(cfg, "0131")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('public.target_mixes')")).scalar_one() is None
