"""One amount option decides whether a bill matches on its own (DESIGN decision 197).

``amount_match`` (exact | within | any) is the one option for both kinds: a
fixed amount starts at ``exact``, an estimated one (and a card payment sized
from its statement) at ``any``. A pair is certain when it is not ambiguous,
its amount passes the option, and who and when are certain by the auto tier
or by the schedule's path (an expected row no schedule made matches by exact
amount instead, decision 222). A
pair that fails only the amount is a card saying the amount changed; on a
fixed schedule accepting it offers the new amount. "If the amount changes"
(``on_price_change``), its settings and the price-change card are gone.

Synthetic data only. Weekly schedules give several occurrences inside the
materialization horizon; occurrences start at the test clock's today.
"""

import os
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.config
from purser import crypto
from purser.core import matching as core
from tests.conftest import TEST_ENCRYPTION_KEY, today
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call

PAYEE = "Example Streaming"
OLD, NEW = "-15.99", "-17.99"


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for path, body in (
        ("/accounts", {"name": "Checking", "type": "checking", "path": "assets.checking"}),
        (
            "/categories",
            {"name": "Streaming", "type": "category_expense", "path": "expenses.streaming"},
        ),
    ):
        resp = admin_client.post(path, json=body)
        assert resp.status_code == 201, resp.text


def _schedule(client: TestClient, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "account": "assets.checking",
        "category": "expenses.streaming",
        "rrule": "FREQ=WEEKLY",
        "dtstart": today().isoformat(),
        "amount": OLD,
        "payee": PAYEE,
        **fields,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    return dict(client.get(f"/schedules/{resp.json()['id']}").json())


def _charge(
    client: TestClient, engine: Engine, schedule: dict[str, Any], i: int, amount: str
) -> str:
    on = date.fromisoformat(schedule["instances"][i]["date"])
    return _imported(client, engine, "assets.checking", amount, on, payee=PAYEE)


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/matching/run")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _match_cards(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "match", "status": "open"})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _events(engine: Engine, type_: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM events WHERE type = :t"), {"t": type_}
            ).scalar_one()
        )


# --------------------------------------------------------------------------
# "Certain" (pure)
# --------------------------------------------------------------------------

OPTIONS = st.one_of(
    st.just(core.AmountMatch(mode="exact")),
    st.just(core.AmountMatch(mode="any")),
    st.builds(
        lambda amount, percent: core.AmountMatch(mode="within", amount=amount, percent=percent),
        st.one_of(st.none(), st.decimals(min_value=0, max_value=50, places=2)),
        st.one_of(st.none(), st.decimals(min_value=1, max_value=50, places=2)),
    ),
)


@st.composite
def _scored(draw: st.DrawFn) -> core.Scored:
    expected = draw(st.decimals(min_value=-500, max_value=-1, places=2))
    variance = draw(st.decimals(min_value=-100, max_value=100, places=2))
    return core.Scored(
        expected_id=draw(st.uuids()),
        candidate_id=draw(st.uuids()),
        score=draw(st.floats(min_value=0, max_value=1)),
        variance=variance,
        tier=draw(st.sampled_from(list(core.Tier))),
        payee=draw(st.floats(min_value=0, max_value=1)),
        date_gap=draw(st.integers(min_value=0, max_value=5)),
        expected_amount=expected,
        estimated=draw(st.booleans()),
        ambiguous=draw(st.booleans()),
    )


class TestCertain:
    @given(scored=_scored(), option=OPTIONS, with_rule=st.booleans())
    def test_a_certain_pair_always_passes_the_option(
        self, scored: core.Scored, option: core.AmountMatch, with_rule: bool
    ) -> None:
        rule = option if with_rule else None
        if core.certain(scored, option, rule):
            assert core.within_tolerance(option, scored.expected_amount, scored.variance)

    @given(scored=_scored(), with_rule=st.booleans())
    def test_exact_with_a_difference_is_never_certain(
        self, scored: core.Scored, with_rule: bool
    ) -> None:
        exact = core.AmountMatch(mode="exact")
        if scored.variance != 0:
            assert not core.certain(scored, exact, exact if with_rule else None)

    @given(scored=_scored())
    def test_on_any_it_is_the_auto_tier_or_the_schedule_path(self, scored: core.Scored) -> None:
        """On ``any`` nothing changes: today's auto tier, or the schedule's
        rule confirming (payee, days, one candidate)."""
        any_ = core.AmountMatch(mode="any")
        assert core.certain(scored, any_, any_) == (
            scored.tier is core.Tier.AUTO or core.who_and_when(any_, scored)
        )


# --------------------------------------------------------------------------
# A fixed amount: exact settles, a different amount is a card that says so
# --------------------------------------------------------------------------


class TestFixed:
    def test_it_starts_at_exact_and_settles_its_amount(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        assert schedule["amount_match"] == "exact"
        _charge(client, migrated_engine, schedule, 0, OLD)
        assert _run(client)["auto_matched"] == 1

    def test_a_different_amount_is_a_card_and_accepting_offers_the_new_amount(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        _charge(client, migrated_engine, schedule, 0, NEW)
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1), stats
        (card,) = _match_cards(client)
        assert card["draft"]["reason"] == "price_changed"

        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        offer = resp.json()["price_change_offer"]
        assert (Decimal(offer["from_amount"]), Decimal(offer["to_amount"])) == (
            Decimal(OLD),
            Decimal(NEW),
        )
        # Accepting the offer is an update of the amount: a fixed bill's new
        # price is told as recurring.price_changed.
        before = _events(migrated_engine, "recurring.price_changed")
        updated = client.patch(f"/schedules/{schedule['id']}", json={"amount": NEW})
        assert updated.status_code == 200, updated.text
        assert _events(migrated_engine, "recurring.price_changed") == before + 1
        with migrated_engine.connect() as conn:
            payload = crypto.decrypt_json(
                bytes(
                    conn.execute(
                        text(
                            "SELECT payload_enc FROM events WHERE type = 'recurring.price_changed'"
                            " AND entity_id = :id"
                        ),
                        {"id": schedule["id"]},
                    ).scalar_one()
                )
            )
        # The new amount reads as the stored one does, whatever the request sent.
        assert (payload["old_estimate"], payload["new_estimate"], payload["delta"]) == (
            "-15.9900",
            "-17.9900",
            "2.0000",
        ), payload
        assert payload["fixed"] is True and "suggestion_id" not in payload

    def test_ten_times_the_amount_the_same_day_no_longer_settles(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Payee and date alone reached 0.80: the amount term no longer lets a
        different amount settle on its own."""
        schedule = _schedule(client)
        _charge(client, migrated_engine, schedule, 0, "-159.90")
        assert _run(client)["auto_matched"] == 0
        (card,) = _match_cards(client)
        assert card["draft"]["reason"] == "price_changed"

    @pytest.mark.parametrize(("amount", "settles"), [("-16.50", True), ("-18.00", False)])
    def test_within_decides_by_the_tolerance(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        amount: str,
        settles: bool,
    ) -> None:
        schedule = _schedule(client, amount_match="within", within_percent="5")
        _charge(client, migrated_engine, schedule, 0, amount)
        stats = _run(client)
        assert stats["auto_matched"] + stats["rule_confirmed"] == (1 if settles else 0)
        if not settles:
            (card,) = _match_cards(client)
            assert card["draft"]["reason"] == "price_changed"

    def test_a_large_difference_never_offers_any_amount(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Two confirmed charges at double the price: the accept offers the
        new amount, never "any amount" as the answer to a new price."""
        schedule = _schedule(client)
        for i in (0, 1):
            _charge(client, migrated_engine, schedule, i, "-31.98")
        _run(client)
        offers = []
        for card in _match_cards(client):
            resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
            assert resp.status_code == 200, resp.text
            offers.append(resp.json())
        assert offers[-1]["amount_match_offer"] is None
        assert offers[-1]["price_change_offer"] is not None


# --------------------------------------------------------------------------
# An estimated amount: any amount settles
# --------------------------------------------------------------------------


class TestEstimated:
    def test_it_starts_at_any_and_settles_a_changed_amount(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_type="estimated", estimate_basis="last")
        assert schedule["amount_match"] == "any"
        _charge(client, migrated_engine, schedule, 0, "-21.40")
        assert _run(client)["rule_confirmed"] == 1

    def test_set_to_exact_a_different_amount_is_a_card(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(
            client, amount_type="estimated", estimate_basis="last", amount_match="exact"
        )
        _charge(client, migrated_engine, schedule, 0, "-21.40")
        _run(client)
        (card,) = _match_cards(client)
        assert card["draft"]["reason"] == "price_changed"

    def test_an_unrelated_row_from_the_payee_alone_in_the_window_settles_it(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The one risk of "any", documented: a different charge from the same
        payee that arrives first, alone inside the date window, settles."""
        schedule = _schedule(client, amount_type="estimated", estimate_basis="last")
        _charge(client, migrated_engine, schedule, 0, "-87.43")
        assert _run(client)["rule_confirmed"] == 1


# --------------------------------------------------------------------------
# A hand entry counts as exact
# --------------------------------------------------------------------------


def _entry(client: TestClient, amount: str) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.streaming",
            "amount": amount,
            "date": today().isoformat(),
            "payee": PAYEE,
            "status": "expected",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


@pytest.mark.parametrize(("posted", "settles"), [("-50.00", True), ("-59.00", False)])
def test_a_hand_entry_settles_only_its_exact_amount(
    seeded: None, client: TestClient, migrated_engine: Engine, posted: str, settles: bool
) -> None:
    """A row no schedule made matches a bank row of exactly its amount
    (decision 222): another amount is no candidate at all, so there is no
    card to say the amount changed."""
    _entry(client, "-50.00")
    _imported(client, migrated_engine, "assets.checking", posted, today(), payee=PAYEE)
    stats = _run(client)
    assert stats["auto_matched"] == (1 if settles else 0)
    if not settles:
        assert (stats["proposed"], stats["unmatched"]) == (0, 1)
        assert _match_cards(client) == []


# --------------------------------------------------------------------------
# Recommend, and a card a person sent back to review
# --------------------------------------------------------------------------


def test_under_recommend_certain_is_recommend_and_a_new_amount_is_price_changed(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    fixed = _schedule(client)
    # The water bill's estimate (30.00) keeps the streaming charge more than
    # the ambiguity margin below the water charge, so its card's reason does
    # not depend on which bill the pass decides first (decision 214's order
    # is by id among bills of one day).
    estimated = _schedule(
        client,
        amount_type="estimated",
        estimate_basis="last",
        payee="Example Water",
        amount="-30.00",
    )
    _charge(client, migrated_engine, fixed, 0, NEW)
    on = date.fromisoformat(estimated["instances"][0]["date"])
    _imported(client, migrated_engine, "assets.checking", "-33.00", on, payee="Example Water")
    stats = _run(client)
    assert stats["auto_matched"] + stats["rule_confirmed"] == 0
    reasons = sorted(c["draft"]["reason"] for c in _match_cards(client))
    assert reasons == ["price_changed", "recommend"]


def test_a_card_sent_back_to_review_is_not_replaced(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """A certain pair replaces an open card, but not one a person sent back
    to review: only a person settles that."""
    schedule = _schedule(client)
    _charge(client, migrated_engine, schedule, 0, OLD)
    assert _run(client)["auto_matched"] == 1
    with migrated_engine.connect() as conn:
        match_id = conn.execute(
            text("SELECT id::text FROM matches WHERE state = 'confirmed'")
        ).scalar_one()
    sent_back = client.post(f"/matching/{match_id}/review")
    assert sent_back.status_code == 200, sent_back.text
    on = date.fromisoformat(schedule["instances"][0]["date"])
    _imported(client, migrated_engine, "assets.checking", OLD, on + timedelta(days=1), payee=PAYEE)
    stats = _run(client)
    assert stats["auto_matched"] + stats["rule_confirmed"] == 0
    (card,) = _match_cards(client)
    assert card["draft"]["reason"] == "returned"


# --------------------------------------------------------------------------
# Defaults, the kind switch, refusals
# --------------------------------------------------------------------------


class TestDefaultsAndSwitch:
    def test_a_statement_sized_card_payment_starts_at_any(self, seeded: None) -> None:
        from purser import schedules

        assert schedules.default_amount_match("fixed", "statement_balance") == "any"
        assert schedules.default_amount_match("fixed", "fixed") == "exact"
        assert schedules.default_amount_match("estimated", None) == "any"

    @pytest.mark.parametrize(
        ("start", "switch", "expected"),
        [
            ({}, {"amount_type": "estimated", "estimate_basis": "last"}, "any"),
            (
                {"amount_type": "estimated", "estimate_basis": "last"},
                {"amount_type": "fixed"},
                "exact",
            ),
            (
                {"amount_type": "estimated", "estimate_basis": "last"},
                {"amount_type": "fixed", "amount_match": "any"},
                "any",
            ),
        ],
    )
    def test_switching_the_kind_resets_the_option_unless_sent(
        self,
        seeded: None,
        client: TestClient,
        start: dict[str, Any],
        switch: dict[str, Any],
        expected: str,
    ) -> None:
        schedule = _schedule(client, **start)
        resp = client.patch(f"/schedules/{schedule['id']}", json=switch)
        assert resp.status_code == 200, resp.text
        assert client.get(f"/schedules/{schedule['id']}").json()["amount_match"] == expected

    def test_an_agent_switching_the_kind_resets_the_option(
        self, seeded: None, client: TestClient, live_server: LiveServer
    ) -> None:
        schedule = _schedule(client, amount_type="estimated", estimate_basis="last")
        assert schedule["amount_match"] == "any"
        operator = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
        assert operator.status_code == 201, operator.text
        (updated,) = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [("update_schedule", {"schedule_id": schedule["id"], "amount_type": "fixed"})],
        )
        assert updated["amount_match"] == "exact", updated

    def test_an_agents_create_names_the_option(
        self, seeded: None, client: TestClient, live_server: LiveServer
    ) -> None:
        operator = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
        assert operator.status_code == 201, operator.text
        base = {
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY",
            "amount": OLD,
            "category": "expenses.streaming",
        }
        created, proposed = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [
                ("create_schedule", {**base, "name": "Stream", "payee": PAYEE}),
                (
                    "create_schedule",
                    {
                        **base,
                        "name": "Power",
                        "payee": "Example Power",
                        "amount_type": "estimated",
                        "estimate_basis": "last",
                        "propose": True,
                    },
                ),
            ],
        )
        assert created["amount_match"] == "exact", created
        assert proposed["amount_match"] == "any", proposed

    @pytest.mark.parametrize(
        ("amount_type", "sent", "kept"),
        [
            ("fixed", {}, ("exact", None)),
            ("estimated", {}, ("any", None)),
            ("estimated", {"amount_match": "exact"}, ("exact", None)),
            ("fixed", {"amount_match": "any"}, ("any", None)),
            ("fixed", {"amount_match": "within", "within_percent": "5"}, ("within", "5.00")),
        ],
    )
    def test_a_proposal_keeps_the_option_it_is_sent_else_its_kinds(
        self,
        seeded: None,
        client: TestClient,
        amount_type: str,
        sent: dict[str, str],
        kept: tuple[str, str | None],
    ) -> None:
        body = {
            "account": "assets.checking",
            "category": "expenses.streaming",
            "rrule": "FREQ=WEEKLY",
            "dtstart": today().isoformat(),
            "amount": OLD,
            "amount_type": amount_type,
            "payee": PAYEE,
            "propose": True,
            **sent,
        }
        if amount_type == "estimated":
            body["estimate_basis"] = "last"
        proposed = client.post("/schedules", json=body)
        assert proposed.status_code == 201, proposed.text
        (card,) = client.get("/suggestions", params={"kind": "schedule"}).json()
        accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert accepted.status_code == 200, accepted.text
        (schedule,) = client.get("/schedules").json()
        assert (schedule["amount_match"], schedule["within_percent"]) == kept, schedule

    def test_the_removed_fields_and_settings_are_refused(
        self, seeded: None, client: TestClient
    ) -> None:
        resp = client.post(
            "/schedules",
            json={
                "account": "assets.checking",
                "category": "expenses.streaming",
                "rrule": "FREQ=WEEKLY",
                "dtstart": today().isoformat(),
                "amount": OLD,
                "payee": PAYEE,
                "on_price_change": "ask",
            },
        )
        assert resp.status_code == 422
        for key, value in (
            ("price_change_default", "alert"),
            ("price_change_min_amount", "1.00"),
            ("price_change_min_percent", "2"),
            ("price_change_confirm_after", 2),
        ):
            assert client.put("/config", json={key: value}).status_code == 422
        values = client.get("/config").json()["values"]
        assert not any(k.startswith("price_change") for k in values)


# --------------------------------------------------------------------------
# Migration 0097
# --------------------------------------------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_amount_option WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_amount_option"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_amount_option"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def test_migration_0097_maps_once_and_the_downgrade_restores_the_kind(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0096")
    schedule = sa.text(
        "INSERT INTO schedules (account_id, rrule, dtstart, amount_type, amount, source,"
        " name_enc, amount_match, on_price_change, payment_amount, later_estimate,"
        " later_window, counterparty_account_id, within_percent)"
        " VALUES (:a, 'FREQ=MONTHLY', DATE '2026-01-01', :t, -80, 'manual',"
        " CAST(:n AS bytea), :m, :p, :pay,"
        " CASE WHEN CAST(:pay AS text) IS NULL THEN NULL ELSE 'statement_average' END,"
        " CASE WHEN CAST(:pay AS text) IS NULL THEN NULL ELSE 6 END,"
        " CASE WHEN CAST(:pay AS text) IS NULL THEN NULL ELSE CAST(:card AS uuid) END,"
        " CASE WHEN CAST(:m AS text) = 'within' THEN 5 ELSE NULL END)"
        " RETURNING id"
    )
    suggestion = sa.text(
        "INSERT INTO suggestions (kind, status, fingerprint, source, draft_enc)"
        " VALUES (:k, 'open', :f, 'detected', '\\x00')"
    )
    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Checking', 'checking', false, CAST('assets.checking' AS ltree))"
                " RETURNING id"
            )
        ).scalar_one()
        card = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Card', 'credit_card', false, CAST('liabilities.card' AS ltree))"
                " RETURNING id"
            )
        ).scalar_one()
        rows = {}
        for name, kind, mode, on_change, pay in (
            ("estimated", "estimated", "exact", "alert", None),
            ("statement", "fixed", "exact", "alert", "statement_balance"),
            ("ignore", "fixed", "exact", "ignore", None),
            ("ask", "fixed", "exact", "ask", None),
            ("alert", "fixed", "exact", "alert", None),
            ("within", "estimated", "within", "alert", None),
        ):
            rows[name] = conn.execute(
                schedule,
                {
                    "a": account,
                    "t": kind,
                    "n": b"\x00",
                    "m": mode,
                    "p": on_change,
                    "pay": pay,
                    "card": str(card),
                },
            ).scalar_one()
        conn.execute(suggestion, {"k": "price_change", "f": "price_change:x:y"})
        conn.execute(suggestion, {"k": "match", "f": "match:x:y"})
        conn.execute(
            sa.text(
                "INSERT INTO app_settings (key, value) VALUES"
                " ('price_change_default', CAST('\"ask\"' AS jsonb)),"
                " ('auto_match', CAST('\"recommend\"' AS jsonb))"
            )
        )

    command.upgrade(cfg, "0097")

    with engine.connect() as conn:
        modes = {
            name: conn.execute(
                sa.text("SELECT amount_match FROM schedules WHERE id = :i"), {"i": row_id}
            ).scalar_one()
            for name, row_id in rows.items()
        }
        kinds = set(conn.execute(sa.text("SELECT kind FROM suggestions")).scalars())
        keys = set(conn.execute(sa.text("SELECT key FROM app_settings")).scalars())
        columns = set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'schedules'"
                )
            ).scalars()
        )
    assert modes == {
        "estimated": "any",
        "statement": "any",
        "ignore": "any",
        "ask": "exact",
        "alert": "exact",
        "within": "within",
    }
    assert kinds == {"match"}
    assert keys == {"auto_match"}
    assert "on_price_change" not in columns
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(suggestion, {"k": "price_change", "f": "price_change:again"})

    command.downgrade(cfg, "0096")

    with engine.begin() as conn:
        assert set(
            conn.execute(sa.text("SELECT DISTINCT on_price_change FROM schedules")).scalars()
        ) == {"alert"}
        conn.execute(suggestion, {"k": "price_change", "f": "price_change:after-downgrade"})
