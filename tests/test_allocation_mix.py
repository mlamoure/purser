"""A security's asset mix (#1345, decision 348): stored beside its price
settings in ``security_mixes``, keyed by the symbol as holdings carry it,
set by the person (REST) or their agent (MCP ``set_symbol_settings``), and
read in one order: their mix, a crypto symbol, account cash, else
Unclassified.

Synthetic symbols, accounts and percentages; Decimal (as strings) throughout.
"""

import os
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
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import IntegrityError

import purser.config
from purser import db
from purser.investments import allocation
from purser.live.topics import ENTITY_TOPICS, HOLDINGS
from purser.models import AuditLog, SecurityMix, SecuritySetting
from tests.conftest import TEST_ENCRYPTION_KEY
from tests.test_mcp import LiveServer, _mcp_call

QUANTUM = Decimal("0.0001")


def _sym(prefix: str = "MIX") -> str:
    return f"{prefix}{uuid.uuid4().hex[:5].upper()}"


def _put(client: TestClient, symbol: str, mix: dict[str, str] | None) -> Any:
    return client.put("/investments/allocation/mix", json={"symbol": symbol, "mix": mix})


def _stored(symbol: str) -> SecurityMix | None:
    with db.get_sessionmaker()() as session:
        return session.get(SecurityMix, symbol)


def _audits(action: str) -> list[dict[str, Any]]:
    with db.get_sessionmaker()() as session:
        return [
            a.before_after or {}
            for a in session.execute(
                select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.at)
            ).scalars()
        ]


# ---------------------------------------------------------------------------
# The key: a ticker as symbol_of spells it, else the text a feed sent
# ---------------------------------------------------------------------------

KEY_CASES = [
    ("VTI", "VTI"),
    ("vti", "VTI"),
    ("  brk.b ", "BRK.B"),
    ("btc-usd", "BTC-USD"),
    ("12345", "12345"),
    ("Target Retirement 2050 Trust II", "Target Retirement 2050 Trust II"),
    ("  Stable Value Fund  ", "Stable Value Fund"),
    ("UNKNOWN #a1b2c3", "UNKNOWN #a1b2c3"),
    ("ABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),  # 16 characters: no ticker, kept as sent
    ("abcdefghijklmnop", "abcdefghijklmnop"),
    ("-LEADING", "-LEADING"),
    ("\tvti\n", "VTI"),  # ASCII whitespace is stripped
    ("VTI\xa0", "VTI\xa0"),  # other whitespace is not: kept as sent, no ticker
]

# Known differences, not pinned against SQL: Python upper-cases one
# character into two ("ß" -> "SS", "ﬁ" -> "FI"), which then reads as a
# ticker; Postgres' upper() maps one character to one and keeps them. No
# feed has sent such a symbol; Unicode case handling is not built.
KNOWN_DIFFERENCES = [("ß", "SS"), ("ﬁ", "FI")]


@pytest.mark.parametrize(("raw", "key"), KEY_CASES + KNOWN_DIFFERENCES)
def test_the_key_is_a_ticker_or_the_text_as_sent(raw: str, key: str) -> None:
    assert allocation.mix_key(raw) == key


def test_the_sql_key_is_the_python_key(migrated_engine: Engine) -> None:
    """Reads join holdings to mixes in SQL (2.2): the same rule, pinned."""
    column = sa.column("raw", sa.Text)
    values = sa.values(column, name="cases").data([(raw,) for raw, _key in KEY_CASES])
    with migrated_engine.connect() as conn:
        got = conn.execute(select(column, allocation.mix_key_sql(column)).select_from(values)).all()
    assert {raw: key for raw, key in got} == {raw: allocation.mix_key(raw) for raw, _ in KEY_CASES}


# ---------------------------------------------------------------------------
# Splitting a value into class parts
# ---------------------------------------------------------------------------


@st.composite
def _mixes(draw: st.DrawFn) -> dict[str, Decimal]:
    """A valid mix: whole ten-thousandths of a percent summing to 100."""
    classes = draw(
        st.lists(st.sampled_from(allocation.CLASSES), min_size=1, max_size=8, unique=True)
    )
    units = 1_000_000  # 100% in ten-thousandths
    cuts = sorted(
        draw(st.lists(st.integers(0, units), min_size=len(classes) - 1, max_size=len(classes) - 1))
    )
    bounds = [0, *cuts, units]
    return {c: Decimal(bounds[i + 1] - bounds[i]) / 10_000 for i, c in enumerate(classes)}


@settings(max_examples=300, deadline=None)
@given(
    value=st.decimals(
        min_value=Decimal("-1e9"), max_value=Decimal("1e9"), places=4, allow_nan=False
    ),
    mix=_mixes(),
)
def test_a_values_parts_add_up_to_it_exactly(value: Decimal, mix: dict[str, Decimal]) -> None:
    parts = allocation.split_parts(value, mix)
    assert sum(parts.values(), Decimal(0)) == value
    assert set(parts) <= set(mix)
    for cls, part in parts.items():
        exact = value * mix[cls] / 100
        assert abs(part - exact) <= QUANTUM
        assert part == part.quantize(QUANTUM)


def test_a_three_way_third_is_rounded_by_largest_remainder() -> None:
    third = Decimal("33.3333")
    parts = allocation.split_parts(
        Decimal("100.0000"),
        {"us_stocks": third, "bonds": third, "cash": Decimal("33.3334")},
    )
    assert sum(parts.values()) == Decimal("100.0000")
    assert sorted(parts.values()) == [Decimal("33.3333"), Decimal("33.3333"), Decimal("33.3334")]


# ---------------------------------------------------------------------------
# Where a holding's mix comes from
# ---------------------------------------------------------------------------


def _row(symbol: str, **weights: str) -> SecurityMix:
    return SecurityMix(
        symbol=symbol,
        origin="manual",
        **{c: Decimal(weights.get(c, "0")) for c in allocation.CLASSES},
    )


def test_a_stored_mix_wins_then_a_crypto_symbol_else_unclassified() -> None:
    mixes = {
        "BTC-USD": _row("BTC-USD", other="100"),
        "TDF": _row("TDF", us_stocks="54", bonds="46"),
    }
    crypto = frozenset({"BTC-USD", "ETH-USD"})
    stored = allocation.mix_of("BTC-USD", mixes, crypto)
    assert (stored.weights, stored.source, stored.origin) == (
        {"other": Decimal("100")},
        "set",
        "manual",
    )
    blend = allocation.mix_of("TDF", mixes, crypto)
    assert blend.weights == {"us_stocks": Decimal("54"), "bonds": Decimal("46")}
    coin = allocation.mix_of("ETH-USD", mixes, crypto)
    assert (coin.weights, coin.source, coin.origin) == ({"crypto": Decimal(100)}, "crypto", None)
    # A single stock: nothing stored says what it is.
    stock = allocation.mix_of("EXCO", mixes, crypto)
    assert (stock.weights, stock.source) == ({"unclassified": Decimal(100)}, None)
    assert allocation.ACCOUNT_CASH.weights == {"cash": Decimal(100)}
    assert allocation.ACCOUNT_CASH.source == "cash"


def test_crypto_keys_match_a_lowercase_symbol(admin_client: TestClient) -> None:
    coin = f"S{uuid.uuid4().hex[:4].upper()}-USD"
    resp = admin_client.put(f"/prices/symbols/{coin}", json={"kind": "crypto"})
    assert resp.status_code == 200, resp.text
    with db.get_sessionmaker()() as session:
        keys = allocation.crypto_keys(session)
    assert allocation.mix_key(coin.lower()) in keys


# ---------------------------------------------------------------------------
# The person's write: PUT /investments/allocation/mix
# ---------------------------------------------------------------------------


def test_a_blend_is_stored_and_read_back(admin_client: TestClient) -> None:
    fund = _sym()
    resp = _put(
        admin_client,
        fund,
        {"us_stocks": "54.0", "international_stocks": "36.25", "bonds": "9.75"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "symbol": fund,
        "mix": {"us_stocks": "54.0000", "international_stocks": "36.2500", "bonds": "9.7500"},
        "origin": "manual",
    }
    row = _stored(fund)
    assert row is not None
    assert (row.us_stocks, row.international_stocks, row.bonds, row.cash) == (
        Decimal("54.0000"),
        Decimal("36.2500"),
        Decimal("9.7500"),
        Decimal("0.0000"),
    )


@pytest.mark.parametrize(
    ("mix", "words"),
    [
        ({"us_stocks": "60", "bonds": "38.5"}, "98.5%"),
        ({"us_stocks": "100.0001"}, "100.0001%"),
        ({"us_stocks": "101", "cash": "-1"}, "between 0 and 100"),
        ({"us_stocks": "99.99999", "bonds": "0.00001"}, "4 decimal places"),
        ({}, "0%"),
    ],
)
def test_a_mix_that_is_not_exactly_100_is_refused(
    admin_client: TestClient, mix: dict[str, str], words: str
) -> None:
    fund = _sym()
    resp = _put(admin_client, fund, mix)
    assert resp.status_code == 422, resp.text
    assert words in resp.text
    assert _stored(fund) is None


def test_an_unknown_class_is_refused(admin_client: TestClient) -> None:
    assert _put(admin_client, _sym(), {"gold": "100"}).status_code == 422


@pytest.mark.parametrize("huge", ["1e30", "-1e30"])
def test_a_huge_share_is_refused_by_class(admin_client: TestClient, huge: str) -> None:
    fund = _sym()
    resp = _put(admin_client, fund, {"us_stocks": huge})
    assert resp.status_code == 422, resp.text
    assert "the us_stocks share must be between 0 and 100" in resp.text
    assert _stored(fund) is None


def test_the_database_refuses_a_partial_mix(migrated_engine: Engine) -> None:
    """The CHECK is the backstop: no code path can store a mix that is not 100."""
    with pytest.raises(IntegrityError), migrated_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO security_mixes (symbol, us_stocks, bonds, origin)"
                " VALUES (:s, 60, 39, 'manual')"
            ),
            {"s": _sym()},
        )


def test_a_ticker_is_keyed_as_symbol_of_spells_it(admin_client: TestClient) -> None:
    fund = _sym()
    resp = _put(admin_client, f"  {fund.lower()} ", {"us_stocks": "100"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["symbol"] == fund
    assert _stored(fund) is not None


def test_a_plan_fund_named_by_description_is_classified(admin_client: TestClient) -> None:
    fund = f"Target Retirement 2050 Trust {uuid.uuid4().hex[:6]}"
    resp = _put(admin_client, f" {fund} ", {"us_stocks": "54", "international_stocks": "46"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["symbol"] == fund
    assert _stored(fund) is not None


def test_a_new_mix_replaces_the_old_and_null_clears_it(admin_client: TestClient) -> None:
    fund = _sym()
    assert _put(admin_client, fund, {"us_stocks": "100"}).status_code == 200
    assert _put(admin_client, fund, {"bonds": "100"}).json()["mix"] == {"bonds": "100.0000"}
    resp = _put(admin_client, fund, None)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"symbol": fund, "mix": None, "origin": None}
    assert _stored(fund) is None


def test_every_write_is_audited(admin_client: TestClient) -> None:
    fund = _sym()
    _put(admin_client, fund, {"us_stocks": "100"})
    _put(admin_client, fund, {"us_stocks": "70", "bonds": "30"})
    _put(admin_client, fund, None)
    rows = [
        a
        for a in _audits("price.symbol_mix")
        if (a.get("after") or a.get("before") or {}).get("symbol") == fund
    ]
    assert [(r["before"], r["after"]) for r in rows] == [
        (None, {"symbol": fund, "mix": {"us_stocks": "100.0000"}, "origin": "manual"}),
        (
            {"symbol": fund, "mix": {"us_stocks": "100.0000"}, "origin": "manual"},
            {
                "symbol": fund,
                "mix": {"us_stocks": "70.0000", "bonds": "30.0000"},
                "origin": "manual",
            },
        ),
        (
            {
                "symbol": fund,
                "mix": {"us_stocks": "70.0000", "bonds": "30.0000"},
                "origin": "manual",
            },
            None,
        ),
    ]
    # Its notice refreshes the holdings views (the Allocation and Holdings tabs).
    with db.get_sessionmaker()() as session:
        entity = session.execute(
            select(AuditLog.entity_type).where(AuditLog.action == "price.symbol_mix").limit(1)
        ).scalar_one()
    assert HOLDINGS in ENTITY_TOPICS[entity]


def test_clearing_a_symbol_with_no_mix_writes_nothing(admin_client: TestClient) -> None:
    fund = _sym()
    before = len(_audits("price.symbol_mix"))
    assert _put(admin_client, fund, None).status_code == 200
    assert len(_audits("price.symbol_mix")) == before


def test_an_agent_token_is_the_agents_and_a_read_token_is_refused(
    admin_client: TestClient,
) -> None:
    fund = _sym()
    writer = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
    reader = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
    body = {"symbol": fund, "mix": {"cash": "100"}}
    denied = admin_client.put(
        "/investments/allocation/mix",
        json=body,
        headers={"Authorization": f"Bearer {reader.json()['token']}"},
    )
    assert denied.status_code == 403
    done = admin_client.put(
        "/investments/allocation/mix",
        json=body,
        headers={"Authorization": f"Bearer {writer.json()['token']}"},
    )
    assert done.status_code == 200, done.text
    assert done.json()["origin"] == "agent"


def test_a_mix_leaves_the_price_settings_alone(admin_client: TestClient) -> None:
    fund = _sym()
    admin_client.put(f"/prices/symbols/{fund}", json={"aliases": {"eodhd": f"{fund}.US"}})
    assert _put(admin_client, fund, {"us_stocks": "100"}).status_code == 200
    with db.get_sessionmaker()() as session:
        setting = session.get(SecuritySetting, fund)
        assert setting is not None
        assert setting.aliases == {"eodhd": f"{fund}.US"}


# ---------------------------------------------------------------------------
# The agent's write: set_symbol_settings(mix=...)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def writer(admin_client: TestClient) -> str:
    resp = admin_client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
    return str(resp.json()["token"])


def test_the_agent_classifies_through_the_symbol_settings_tool(
    live_server: LiveServer, writer: str
) -> None:
    fund = _sym()
    settings_before = len(_audits("price.symbol_settings"))
    (answer,) = _mcp_call(
        live_server.url,
        writer,
        [
            (
                "set_symbol_settings",
                {"symbol": fund.lower(), "mix": {"us_stocks": "60", "bonds": "40"}},
            )
        ],
    )
    assert answer["symbol"] == fund
    assert answer["mix"] == {"us_stocks": "60.0000", "bonds": "40.0000"}
    row = _stored(fund)
    assert row is not None and row.origin == "agent"
    # A mix alone touches no price setting: no no-op settings audit row.
    assert len(_audits("price.symbol_settings")) == settings_before
    mixes = [a for a in _audits("price.symbol_mix") if (a.get("after") or {}).get("symbol") == fund]
    assert len(mixes) == 1
    with db.get_sessionmaker()() as session:
        assert session.get(SecuritySetting, fund) is None

    (cleared,) = _mcp_call(
        live_server.url, writer, [("set_symbol_settings", {"symbol": fund, "mix": {}})]
    )
    assert cleared["mix"] is None
    assert _stored(fund) is None


def test_the_tool_sets_a_mix_and_a_type_in_one_call(live_server: LiveServer, writer: str) -> None:
    coin = f"S{uuid.uuid4().hex[:4].upper()}-USD"
    (answer,) = _mcp_call(
        live_server.url,
        writer,
        [("set_symbol_settings", {"symbol": coin, "kind": "crypto", "mix": {"other": "100"}})],
    )
    assert answer["kind"] == "crypto"
    assert answer["mix"] == {"other": "100.0000"}


def test_the_tool_refuses_a_huge_share_by_class(live_server: LiveServer, writer: str) -> None:
    (answer,) = _mcp_call(
        live_server.url,
        writer,
        [("set_symbol_settings", {"symbol": _sym(), "mix": {"bonds": "1e30"}})],
    )
    assert "the bonds share must be between 0 and 100" in answer["error"]


def test_a_description_takes_only_a_mix(live_server: LiveServer, writer: str) -> None:
    fund = f"Stable Value Fund {uuid.uuid4().hex[:6]}"
    refused, wrong, done = _mcp_call(
        live_server.url,
        writer,
        [
            ("set_symbol_settings", {"symbol": fund, "kind": "security", "mix": {"cash": "100"}}),
            ("set_symbol_settings", {"symbol": fund, "mix": {"cash": "99"}}),
            ("set_symbol_settings", {"symbol": fund, "mix": {"cash": "100"}}),
        ],
    )
    assert "not a ticker: only its mix can be set" in refused["error"]
    assert "99%" in wrong["error"]
    assert done["mix"] == {"cash": "100.0000"}
    assert done["symbol"] == fund


def test_the_tool_without_a_mix_keeps_it(live_server: LiveServer, writer: str) -> None:
    fund = _sym()
    first, second = _mcp_call(
        live_server.url,
        writer,
        [
            ("set_symbol_settings", {"symbol": fund, "mix": {"bonds": "100"}}),
            ("set_symbol_settings", {"symbol": fund, "skip_providers": True}),
        ],
    )
    assert first["mix"] == {"bonds": "100.0000"}
    assert second["mix"] == {"bonds": "100.0000"}
    assert second["skip_providers"] is True


# ---------------------------------------------------------------------------
# portfolio() keeps one tax type (the allocation reads' scope, 2.1)
# ---------------------------------------------------------------------------


def test_the_portfolio_keeps_one_tax_type(admin_client: TestClient) -> None:
    from purser.holdings.portfolio import portfolio

    ids = {}
    for kind in ("brokerage", "traditional_ira", "roth_ira"):
        resp = admin_client.post(
            "/accounts",
            json={
                "name": f"Synthetic {kind}",
                "type": "brokerage",
                "path": f"assets.alloc_{uuid.uuid4().hex[:10]}",
                "investment_kind": kind,
                "holdings_source": "manual",
            },
        )
        assert resp.status_code == 201, resp.text
        ids[kind] = resp.json()["id"]
    with db.get_sessionmaker()() as session:
        deferred = portfolio(session, tax_treatment="tax_deferred")
        retirement_free = portfolio(session, group="retirement", tax_treatment="tax_free")
        every = portfolio(session)
    assert [str(a.account_id) for a in deferred.accounts] == [ids["traditional_ira"]]
    assert [str(a.account_id) for a in retirement_free.accounts] == [ids["roth_ira"]]
    assert len(every.accounts) == 3
    # The scope choices are the groups every open account uses, whatever the filter.
    assert deferred.groups == every.groups


# ---------------------------------------------------------------------------
# Migration 0128
# ---------------------------------------------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_mix WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_mix"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_mix"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def test_migration_0128_adds_and_drops_the_table(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0128")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO security_mixes (symbol, us_stocks, bonds, origin)"
                " VALUES ('SYNFD', 54.5, 45.5, 'agent')"
            )
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            text("INSERT INTO security_mixes (symbol, cash, origin) VALUES (' PAD', 100, 'manual')")
        )
    command.downgrade(cfg, "0127")
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT to_regclass('public.security_mixes')")).scalar_one() is None
        )
