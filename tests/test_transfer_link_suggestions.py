"""Transfer-link rules a link makes, scoped to a payee (issue #271,
DESIGN decision 67; the card retired by decision 241, issue #1228).

The hidden payee memory #253 proposed learned from one confirm, applied
retroactively without a count confirm, was never unlearned on unlink, and
broke when a rename aliased the payee. A rule is made only when the person
asks with the link ("Link these automatically from now on"), and:

- the payee scope follows rename aliases;
- unlinking a plain link leaves nothing that links by itself;
- the surfaces (REST, MCP) take ``create_rule`` and file no card;
- the scope and the prefix only ever narrow a declared pair.

The helpers here are shared by the other transfer-link test files.
Synthetic data only. Every seeded date is a fixed day (offsets from DAY0), so
nothing here depends on today or on where it falls in the month (#262).
"""

import os
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.config
import purser.db
from purser import crypto
from purser import rules as rules_service
from purser.core import ledger as core_ledger
from tests.conftest import TEST_ENCRYPTION_KEY
from tests.test_mcp import (  # noqa: F401 (fixture re-export)
    LiveServer,
    _mcp_call,
    seeded_tokens,
)

DAY0 = date(2026, 5, 4)
CHECKING, SAVINGS = "assets.checking", "assets.savings"
# Descriptors with no name signal: no transfer keyword, and no token naming
# the counterparty account ("Checking" / "Reserve").
OUT_TEXT = "ZEPHYR BKG SVC SENT"
IN_TEXT = "ZEPHYR FUNDS RECEIVED"
OTHER_OUT, OTHER_IN = "NORTHWIND DEBIT", "NORTHWIND CREDIT"


def _day(offset: int) -> date:
    return DAY0 + timedelta(days=offset)


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    ids: dict[str, str] = {}
    for name, type_, path in (("Checking", "checking", CHECKING), ("Reserve", "savings", SAVINGS)):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
        ids[path] = resp.json()["id"]
    return ids


def _bank_row(engine: Engine, account_path: str, amount: str, on: date, payee: str | None) -> str:
    """A posted one-sided import row, its payee resolved by blind index the
    way the importer resolves it — so two rows with the same text share one
    payee, exactly as in production."""
    with engine.begin() as conn:
        account_id = conn.execute(
            text("SELECT id FROM accounts WHERE path = :p"), {"p": account_path}
        ).scalar_one()
        category = conn.execute(
            text("SELECT id FROM accounts WHERE path = 'expenses.uncategorized'")
        ).scalar_one_or_none()
        if category is None:
            category = conn.execute(
                text(
                    "INSERT INTO accounts (name, type, is_virtual, path) VALUES "
                    "('Uncategorized', 'category_expense', true, 'expenses.uncategorized')"
                    " RETURNING id"
                )
            ).scalar_one()
        payee_id = None
        if payee is not None:
            bidx = crypto.blind_index(core_ledger.normalize_payee(payee))
            payee_id = conn.execute(
                text("SELECT id FROM payees WHERE name_bidx = :b"), {"b": bidx}
            ).scalar_one_or_none()
            if payee_id is None:
                payee_id = conn.execute(
                    text("INSERT INTO payees (name_enc, name_bidx) VALUES (:n, :b) RETURNING id"),
                    {"n": crypto.encrypt(payee), "b": bidx},
                ).scalar_one()
        tx_id = conn.execute(
            text(
                "INSERT INTO transactions (date, payee_id, description_enc, status, origin)"
                " VALUES (:d, :p, :desc, 'posted', 'import') RETURNING id"
            ),
            {"d": on, "p": payee_id, "desc": crypto.encrypt(payee or "BANK LINE")},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO postings (transaction_id, account_id, amount) VALUES "
                "(:tx, :acct, :amt), (:tx, :cat, :neg)"
            ),
            {
                "tx": tx_id,
                "acct": account_id,
                "amt": Decimal(amount),
                "cat": category,
                "neg": -Decimal(amount),
            },
        )
    return str(tx_id)


def _pair(
    engine: Engine,
    amount: str,
    out_day: int,
    in_day: int,
    *,
    out_text: str | None = OUT_TEXT,
    in_text: str | None = IN_TEXT,
    source: str = CHECKING,
    to: str = SAVINGS,
) -> tuple[str, str]:
    """``amount`` leaves ``source`` on ``out_day`` and lands on ``to``."""
    out_id = _bank_row(engine, source, f"-{amount}", _day(out_day), out_text)
    in_id = _bank_row(engine, to, amount, _day(in_day), in_text)
    return out_id, in_id


def _reachable(
    engine: Engine,
    *,
    out_text: str | None = OUT_TEXT,
    in_text: str | None = IN_TEXT,
    amount: str = "11.00",
) -> tuple[str, str]:
    """An older unlinked pair from the same payees that nothing links on its
    own. The rule a confirm drafts would link it, so the confirm files its
    card (decision 234: a card only for a rule with something to do)."""
    return _pair(engine, amount, -60, -60, out_text=out_text, in_text=in_text)


def _confirm(client: TestClient, out_id: str, in_id: str, **flags: Any) -> dict[str, Any]:
    resp = client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": out_id, "incoming_id": in_id, **flags},
    )
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _links(client: TestClient, status: str = "open") -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "transfer_link", "status": status})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _sweep() -> dict[str, int]:
    """The nightly auto-link pass, committed."""
    from purser import transfers

    with purser.db.get_sessionmaker()() as session:
        stats = transfers.auto_link_pass(session)
        session.commit()
    return stats


def _merged_into(engine: Engine, tx_id: str) -> str | None:
    """The transfer a bank row was voided into, or None while it is live."""
    with engine.connect() as conn:
        status, superseded_by = conn.execute(
            text("SELECT status, superseded_by::text FROM transactions WHERE id = :id"),
            {"id": tx_id},
        ).one()
    return str(superseded_by) if status == "void" else None


def _count(engine: Engine, sql: str, **params: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params).scalar_one())


class TestAliasesAndUnlink:
    def test_the_scope_follows_a_rename_alias(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """#253's memory keyed on the exact payee_id, so a rename that merged
        payees silently disabled it. The scope resolves the alias group."""
        _reachable(migrated_engine)
        made = _confirm(
            client,
            *_pair(migrated_engine, "250.00", 0, 2),
            create_rule=True,
            link_earlier=True,
            confirm_links=1,
        )
        assert made["linked_by_rule"] == 1
        # A live row still carrying the raw payee, so a rename's
        # apply-history has something to alias.
        _bank_row(migrated_engine, CHECKING, "-12.34", _day(5), OUT_TEXT)

        rename = client.post(
            "/rules",
            json={
                "type": "rename",
                "match_field": "payee",
                "match_mode": "prefix",
                "match_text": "zephyr bkg",
                "payee_name": "Zephyr Brokerage",
                "activate": True,
            },
        )
        assert rename.status_code == 201, rename.text
        aliased = client.post(
            f"/rules/{rename.json()['id']}/apply-history", json={"dry_run": False}
        )
        assert aliased.status_code == 200, aliased.text
        assert aliased.json()["payees_aliased"] == 1

        # Rows imported from now on carry the friendly payee. The pair rule
        # still covers them, and now reads under the payee's current name.
        out_id, in_id = _pair(migrated_engine, "300.00", 30, 31, out_text="Zephyr Brokerage")
        assert _sweep()["transfers_auto_linked"] == 1
        assert _merged_into(migrated_engine, out_id) is not None
        assert _merged_into(migrated_engine, out_id) == _merged_into(migrated_engine, in_id)
        (listed,) = [r for r in client.get("/rules").json() if r["type"] == "transfer_link"]
        assert listed["payee_scope"] == "Zephyr Brokerage"

    def test_an_aliased_payee_is_covered_by_the_rule_it_already_has(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _confirm(client, *_pair(migrated_engine, "250.00", 0, 2), create_rule=True)
        (rule,) = [r for r in client.get("/rules").json() if r["type"] == "transfer_link"]
        friendly = _bank_row(migrated_engine, CHECKING, "-1.00", _day(3), "Zephyr Brokerage")
        # What a rename's apply-history does: alias the raw payee onto the
        # friendly one.
        with purser.db.get_sessionmaker()() as session:
            raw = session.execute(
                text("SELECT payee_scope_id FROM rules WHERE id = :id"), {"id": rule["id"]}
            ).scalar_one()
            target = session.execute(
                text("SELECT payee_id FROM transactions WHERE id = :id"), {"id": friendly}
            ).scalar_one()
            rules_service.alias_payee(session, source_id=raw, target_id=target, token=None)
            session.commit()
        ids = _pair(migrated_engine, "75.00", 30, 30, out_text="Zephyr Brokerage")
        preview = client.post("/matching/link-preview", json={"transaction_ids": list(ids)})
        assert preview.json()["covered_by"]["id"] == rule["id"]
        again = _confirm(client, *ids, create_rule=True)
        assert again["covered_by"]["id"] == rule["id"] and "rule_id" not in again

    def test_unlink_leaves_no_hidden_auto_link(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """#253's reproduction: confirm, unlink, and the next pair from the
        same payee still auto-linked. A plain link leaves nothing that links
        by itself — no rule, no card."""
        _reachable(migrated_engine)
        out_id, in_id = _pair(migrated_engine, "250.00", 0, 2)
        confirmed = _confirm(client, out_id, in_id)
        assert confirmed["repeats"] is True  # the older pair: the agent may ask
        unlinked = client.post(
            f"/transactions/{confirmed['merged_transaction_id']}/unlink-transfer"
        )
        assert unlinked.status_code == 200, unlinked.text

        next_out, next_in = _pair(migrated_engine, "250.00", 30, 31)
        assert _sweep() == {"transfers_absorbed": 0, "transfers_auto_linked": 0}
        assert _merged_into(migrated_engine, next_out) is None
        assert _merged_into(migrated_engine, next_in) is None
        assert client.get("/rules").json() == []
        assert _links(client, "all") == []


# --------------------------------------------------------------------------
# Surfaces: REST filters, MCP
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


class TestSurfaces:
    def test_rest_kind_filter_and_no_card(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _reachable(migrated_engine)
        _confirm(client, *_pair(migrated_engine, "250.00", 0, 2))
        assert _links(client, "all") == []
        assert client.get("/suggestions", params={"kind": "bogus"}).status_code == 422

    def test_mcp_preview_and_confirm_with_create_rule(
        self,
        seeded_tokens: dict[str, str],  # noqa: F811
        live_server: LiveServer,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        resp = client.post(
            "/accounts", json={"name": "Reserve", "type": "savings", "path": SAVINGS}
        )
        assert resp.status_code == 201, resp.text
        out_id, in_id = _pair(migrated_engine, "250.00", 0, 2)
        same_out, _ = _pair(migrated_engine, "125.00", 30, 30)

        # A read-only token previews but cannot link.
        preview, denied = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [
                ("preview_link_rule", {"transaction_ids": [out_id, in_id]}),
                ("confirm_transfer", {"outgoing_id": out_id, "incoming_id": in_id}),
            ],
        )
        assert preview["repeats"] is True and preview["earlier"] == 1
        assert OUT_TEXT in preview["rule"]["sentence"]
        assert "error" in denied
        confirmed, listed, rules = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "confirm_transfer",
                    {
                        "outgoing_id": out_id,
                        "incoming_id": in_id,
                        "create_rule": True,
                        "link_earlier": True,
                        "confirm_links": 1,
                    },
                ),
                ("list_suggestions", {"kind": "transfer_link"}),
                ("list_rules", {"type": "transfer_link"}),
            ],
        )
        assert confirmed["linked_by_rule"] == 1
        assert listed["returned"] == 0
        (rule,) = rules["rules"]
        assert rule["id"] == confirmed["rule_id"]
        assert rule["state"] == "active" and rule["payee_scope"] == OUT_TEXT
        assert "Reserve" in rule["sentence"]
        assert _merged_into(migrated_engine, same_out) is not None


# --------------------------------------------------------------------------
# Pure: the scope only ever narrows a declared pair
# --------------------------------------------------------------------------

PAYEES = [uuid.UUID(int=n) for n in range(1, 6)]
NAMES = ["EXAMPLE PAYEE 0817", "Example Payee 3000 CA", "EXAMPLE PAYEES 12", "OTHER 0817"]
A, B = uuid.UUID(int=101), uuid.UUID(int=102)


class TestScopeProperty:
    @given(
        group=st.frozensets(st.sampled_from(PAYEES), min_size=1),
        legs=st.tuples(
            st.one_of(st.none(), st.sampled_from(PAYEES)),
            st.one_of(st.none(), st.sampled_from(PAYEES)),
        ),
        gap=st.integers(min_value=0, max_value=6),
        window=st.integers(min_value=0, max_value=14),
    )
    @settings(max_examples=300, deadline=None)
    def test_a_payee_scope_narrows_and_never_widens(
        self,
        group: frozenset[uuid.UUID],
        legs: tuple[uuid.UUID | None, uuid.UUID | None],
        gap: int,
        window: int,
    ) -> None:
        def declared(payees: frozenset[uuid.UUID] | None) -> list[rules_service.DeclaredPair]:
            return [
                rules_service.DeclaredPair(
                    rule_id=uuid.UUID(int=7),
                    accounts=frozenset({A, B}),
                    amount_exact=None,
                    effective_from=None,
                    window_days=window,
                    payees=payees,
                )
            ]

        rows = tuple(SimpleNamespace(payee_id=leg, payee=None) for leg in legs)

        def covered(payees: frozenset[uuid.UUID] | None) -> bool:
            return (
                rules_service.pair_declared(
                    declared(payees), A, B, Decimal("10.00"), DAY0, gap_days=gap, legs=rows
                )
                is not None
            )

        whole_pair = covered(None)
        scoped = covered(group)
        assert not scoped or whole_pair  # a scope never adds a link
        assert scoped == (whole_pair and any(leg in group for leg in legs if leg is not None))
        # The same holds for the widened stage's window lookup.
        widest = rules_service.declared_window(
            declared(group), A, B, Decimal("10.00"), DAY0, legs=rows
        )
        assert (widest is not None) == any(leg in group for leg in legs if leg is not None)

    @given(
        names=st.tuples(
            st.one_of(st.none(), st.sampled_from(NAMES)),
            st.one_of(st.none(), st.sampled_from(NAMES)),
        ),
        gap=st.integers(min_value=0, max_value=6),
        window=st.integers(min_value=0, max_value=14),
    )
    @settings(max_examples=200, deadline=None)
    def test_a_payee_prefix_narrows_and_never_widens(
        self, names: tuple[str | None, str | None], gap: int, window: int
    ) -> None:
        """Decision 236: a prefix covers a pair when a leg's own payee name
        starts with it; a leg with no payee covers nothing."""

        def declared(prefix: str | None) -> list[rules_service.DeclaredPair]:
            return [
                rules_service.DeclaredPair(
                    rule_id=uuid.UUID(int=7),
                    accounts=frozenset({A, B}),
                    amount_exact=None,
                    effective_from=None,
                    window_days=window,
                    prefix=prefix,
                )
            ]

        rows = tuple(
            SimpleNamespace(
                payee_id=None if name is None else uuid.UUID(int=9),
                payee=None if name is None else SimpleNamespace(name=name),
            )
            for name in names
        )
        whole_pair = rules_service.pair_declared(
            declared(None), A, B, Decimal("10.00"), DAY0, gap_days=gap, legs=rows
        )
        scoped = rules_service.pair_declared(
            declared("example payee"), A, B, Decimal("10.00"), DAY0, gap_days=gap, legs=rows
        )
        starts = any(n is not None and n.upper().startswith("EXAMPLE PAYEE ") for n in names)
        assert (scoped is not None) == (whole_pair is not None and starts)


# --------------------------------------------------------------------------
# Migration 0030 up/down (scratch database, never the suite's)
# --------------------------------------------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_transfer_link_sugg_mig WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_transfer_link_sugg_mig"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_transfer_link_sugg_mig"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _rule_columns(engine: sa.Engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'rules'"
                )
            ).scalars()
        )


def _insert_link_suggestion(conn: sa.Connection, a: Any, b: Any, payee: Any) -> Any:
    return conn.execute(
        sa.text(
            "INSERT INTO suggestions (kind, fingerprint, source, subject_account_id,"
            " subject_payee_id, counterparty_account_id, draft_enc)"
            " VALUES ('transfer_link', :fp, 'confirm', :a, :p, :b, :d) RETURNING id"
        ),
        {"fp": uuid.uuid4().hex, "a": a, "b": b, "p": payee, "d": crypto.encrypt_json({})},
    ).scalar_one()


def test_migration_0030_round_trips(scratch_db: tuple[Config, sa.Engine]) -> None:
    from sqlalchemy.exc import IntegrityError

    cfg, engine = scratch_db
    command.upgrade(cfg, "0029")
    with engine.begin() as conn:
        a, b = (
            conn.execute(
                sa.text(
                    "INSERT INTO accounts (name, type, path) VALUES (:n, 'checking', :p)"
                    " RETURNING id"
                ),
                {"n": name, "p": path},
            ).scalar_one()
            for name, path in (("One", "assets.one"), ("Two", "assets.two"))
        )
        payee = conn.execute(
            sa.text("INSERT INTO payees (name_enc, name_bidx) VALUES (:n, 'x') RETURNING id"),
            {"n": crypto.encrypt("SYNTHETIC PAYEE")},
        ).scalar_one()
        existing = conn.execute(
            sa.text(
                "INSERT INTO rules (type, state, pair_account_a, pair_account_b)"
                " VALUES ('transfer_link', 'active', :a, :b) RETURNING id"
            ),
            {"a": a, "b": b},
        ).scalar_one()
    # Before 0030 the kind CHECK refuses the new kind.
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_link_suggestion(conn, a, b, payee)

    command.upgrade(cfg, "0030")
    assert "payee_scope_id" in _rule_columns(engine)
    with engine.begin() as conn:
        # No backfill: an existing rule keeps declaring the whole pair.
        assert (
            conn.execute(
                sa.text("SELECT payee_scope_id FROM rules WHERE id = :id"), {"id": existing}
            ).scalar_one()
            is None
        )
        scoped = conn.execute(
            sa.text(
                "INSERT INTO rules (type, state, pair_account_a, pair_account_b, payee_scope_id)"
                " VALUES ('transfer_link', 'active', :a, :b, :p) RETURNING id"
            ),
            {"a": a, "b": b, "p": payee},
        ).scalar_one()
        _insert_link_suggestion(conn, a, b, payee)
    # The scope is transfer_link only.
    with pytest.raises(IntegrityError), engine.begin() as conn:
        category = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Dining', 'category_expense', true, 'expenses.dining') RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO rules (type, category_id, payee_scope_id)"
                " VALUES ('categorize', :c, :p)"
            ),
            {"c": category, "p": payee},
        )

    command.downgrade(cfg, "0029")
    assert "payee_scope_id" not in _rule_columns(engine)
    with engine.connect() as conn:
        states = dict(conn.execute(sa.text("SELECT id, state FROM rules")).all())
        # Dropping the scope would widen the rule to its whole pair without
        # the activation confirm, so the scoped rule is disabled instead.
        assert states == {existing: "active", scoped: "disabled"}
        assert conn.execute(sa.text("SELECT COUNT(*) FROM suggestions")).scalar_one() == 0
    with pytest.raises(IntegrityError), engine.begin() as conn:
        _insert_link_suggestion(conn, a, b, payee)

    command.upgrade(cfg, "0030")
    assert "payee_scope_id" in _rule_columns(engine)
