"""One option for automatic matching (issue #1047, DESIGN decision 186).

"When a bank row arrives for something Purser already recorded":
``recommend`` (needs approval) or ``when_certain`` (the default). It governs
transfers, scheduled bills, hand entries and split entries; "certain" is each
kind's own strong-match rule. A schedule keeps only how far its amount may
differ (``amount_match``: exact, within, any) and its days; ``exact`` now
settles an exact-amount match on its own. Under ``recommend`` nothing settles
on its own, schedules with a tolerance included.

Synthetic data only.
"""

import os
from collections.abc import Iterator
from datetime import timedelta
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
from purser.core import matching as core
from tests.conftest import TEST_ENCRYPTION_KEY
from tests.test_amount_match import (
    PAYEE,
    _bank,
    _due,
    _match_row,
    _open_cards,
    _run,
    _schedule,
    seeded,  # noqa: F401 (fixture)
)
from tests.test_matching import _imported
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    IN_TEXT,
    _ago,
    _cards,
    _categorize_pass,
    _categorize_rule,
    _merged_into,
    _pair,
    _pass,
)


@pytest.fixture
def accounts(admin_client: TestClient) -> None:
    for name, type_, path in (("Everyday", "checking", CHECKING), ("Rewards", "credit_card", CARD)):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _recommend(client: TestClient) -> None:
    resp = client.put("/config", json={"auto_match": "recommend"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["values"]["auto_match"] == "recommend"


def _balances(engine: Engine) -> dict[str, Decimal]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.path::text, SUM(p.amount) FROM postings p"
                " JOIN transactions t ON t.id = p.transaction_id"
                " JOIN accounts a ON a.id = p.account_id"
                " WHERE t.status IN ('posted', 'pending') AND NOT a.is_virtual"
                " GROUP BY a.path"
            )
        ).all()
    return {path: Decimal(total) for path, total in rows}


# --------------------------------------------------------------------------
# The option
# --------------------------------------------------------------------------


class TestTheOption:
    def test_it_defaults_to_matching_on_its_own_and_round_trips(
        self, admin_client: TestClient
    ) -> None:
        assert admin_client.get("/config").json()["values"]["auto_match"] == "when_certain"
        _recommend(admin_client)
        bad = admin_client.put("/config", json={"auto_match": "sometimes"})
        assert bad.status_code == 422
        reset = admin_client.delete("/config/auto_match")
        assert reset.status_code == 200, reset.text
        assert reset.json()["values"]["auto_match"] == "when_certain"

    def test_the_old_transfer_setting_is_gone(self, admin_client: TestClient) -> None:
        assert admin_client.put("/config", json={"transfer_auto_link": False}).status_code == 422
        assert "transfer_auto_link" not in admin_client.get("/config").json()["values"]

    def test_an_install_still_setting_the_old_variable_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PURSER_TRANSFER_AUTO_LINK", "false")
        settings = purser.config.Settings()
        assert not hasattr(settings, "transfer_auto_link")


# --------------------------------------------------------------------------
# Certainty (pure): exact is a tolerance of its own
# --------------------------------------------------------------------------


def _scored(**overrides: Any) -> core.Scored:
    from tests.test_amount_match import _scored as scored

    return scored(**overrides)


class TestExact:
    @given(
        expected=st.decimals(min_value=-10000, max_value=10000, places=2),
        variance=st.decimals(min_value=-10000, max_value=10000, places=2),
    )
    def test_exact_takes_no_difference_and_every_wider_mode_takes_what_it_takes(
        self, expected: Decimal, variance: Decimal
    ) -> None:
        exact = core.within_tolerance(core.AmountMatch(mode="exact"), expected, variance)
        assert exact == (variance == 0)
        within = core.AmountMatch(mode="within", amount=Decimal(0))
        if exact:
            assert core.within_tolerance(within, expected, variance)
            assert core.within_tolerance(core.AmountMatch(mode="any"), expected, variance)

    def test_exact_confirms_only_a_sure_exact_pair(self) -> None:
        rule = core.AmountMatch(mode="exact", days=3)
        assert core.certain(_scored(variance=Decimal(0)), rule, rule)
        assert not core.certain(_scored(variance=Decimal("0.01")), rule, rule)
        assert not core.certain(_scored(variance=Decimal(0), ambiguous=True), rule, rule)
        assert not core.certain(_scored(variance=Decimal(0), payee=0.79), rule, rule)
        assert not core.certain(_scored(variance=Decimal(0), date_gap=4), rule, rule)


# --------------------------------------------------------------------------
# Scheduled bills and hand entries
# --------------------------------------------------------------------------


class TestBills:
    def test_an_exact_amount_settles_on_its_own_and_is_listed(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """What was "ask" is "exact": an estimated occurrence whose bank row
        has exactly its amount is confirmed on its own, in Done for you."""
        schedule = _schedule(client)
        assert schedule["amount_match"] == "exact"
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.00", due + timedelta(days=1))

        stats = _run(client)

        assert (stats["rule_confirmed"], stats["proposed"]) == (1, 0), stats
        match = _match_row(migrated_engine, posted)
        assert (match.state, match.auto_rule) == ("confirmed", "exact")
        (item,) = client.get("/matching/auto-confirmed").json()
        assert (item["match_id"], item["rule"], item["label"]) == (match.id, "exact", PAYEE)

    def test_a_different_amount_still_waits(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.01", due)
        assert _run(client)["proposed"] == 1
        # On exact, a certain pair whose amount differs says so (decision 197).
        assert _match_row(migrated_engine, posted).review_reason == "price_changed"

    def test_under_recommend_a_tolerance_settles_nothing(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        _recommend(client)
        schedule = _schedule(client, amount_match="within", within_percent="5")
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-186.00", due)

        stats = _run(client)

        assert (stats["rule_confirmed"], stats["proposed"]) == (0, 1), stats
        assert _match_row(migrated_engine, posted).state == "proposed"
        # Setting a tolerance settles nothing waiting either.
        resp = client.patch(f"/schedules/{schedule['id']}", json={"amount_match": "any"})
        assert resp.status_code == 200, resp.text
        assert _match_row(migrated_engine, posted).state == "proposed"

    def test_under_recommend_the_auto_tier_proposes_and_says_why(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """A fixed bill whose bank row agrees on payee, date and amount: the
        auto tier settles it under "when certain", and only proposes it under
        Recommend, with the reason "recommend"."""
        _recommend(client)
        schedule = _schedule(client, amount_type="fixed", estimate_basis=None)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.00", due)
        before = _balances(migrated_engine)

        stats = _run(client)

        assert (stats["auto_matched"], stats["rule_confirmed"], stats["proposed"]) == (0, 0, 1)
        assert _match_row(migrated_engine, posted).review_reason == "recommend"
        (card,) = _open_cards(client)
        assert card["draft"]["reason"] == "recommend"
        assert _balances(migrated_engine) == before
        # The person approves it.
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert _match_row(migrated_engine, posted).state == "confirmed"

    def test_the_tolerance_offer_waits_for_matching_on_its_own(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """After an accept, the offer to widen an exact schedule's tolerance
        is made only when a tolerance would settle anything."""
        from purser import db, schedules
        from purser.models import Schedule

        schedule = _schedule(client)
        with db.get_sessionmaker()() as session:
            row = session.get(Schedule, schedule["id"])
            assert row is not None
            # No history yet: no offer either way.
            assert schedules.amount_match_offer(session, row) is None
        _recommend(client)
        with db.get_sessionmaker()() as session:
            row = session.get(Schedule, schedule["id"])
            assert row is not None
            assert schedules.amount_match_offer(session, row) is None


# --------------------------------------------------------------------------
# Transfers
# --------------------------------------------------------------------------


class TestTransfers:
    def test_under_recommend_a_certain_pair_is_a_card(
        self,
        accounts: None,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        _recommend(client)
        out_id = _imported(
            client, migrated_engine, CHECKING, "-300.00", _ago(3), payee="ONLINE TRANSFER"
        )
        in_id = _imported(client, migrated_engine, CARD, "300.00", _ago(2), payee=IN_TEXT)

        stats = _pass()

        assert stats["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, out_id) is None
        (card,) = _cards(client, "open")
        assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (out_id, in_id)

    def test_matching_on_its_own_links_it(
        self,
        accounts: None,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        out_id = _imported(
            client, migrated_engine, CHECKING, "-300.00", _ago(3), payee="ONLINE TRANSFER"
        )
        _imported(client, migrated_engine, CARD, "300.00", _ago(2), payee=IN_TEXT)
        assert _pass()["transfers_auto_linked"] == 1
        assert _merged_into(migrated_engine, out_id) is not None


# --------------------------------------------------------------------------
# Property: under Recommend a matching pass changes no balance and settles
# nothing; under "when certain" every settlement keeps the balances
# --------------------------------------------------------------------------


class TestPassInvariants:
    @pytest.mark.parametrize("option", ["recommend", "when_certain"])
    def test_a_pass_never_moves_a_real_balance(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
        option: str,
    ) -> None:
        """Matching settles what was expected against what the bank sent: it
        never moves a real account's balance, whatever the option. Under
        Recommend it confirms nothing on its own; a second pass changes
        nothing."""
        if option == "recommend":
            _recommend(client)
        # Three unlike bills (payee and amount), so no bank row is as likely
        # for another bill: each pair is certain in its own right.
        bills = (
            ("exact", "Aurora Water", "-180.00", {}),
            ("within", "Lumen Power", "-95.50", {"within_percent": "5"}),
            ("any", "Cobalt Gas", "-42.25", {}),
        )
        for mode, payee, amount, extra in bills:
            schedule = _schedule(client, payee=payee, amount=amount, amount_match=mode, **extra)
            due = _due(client, schedule["id"])
            _bank(client, migrated_engine, amount, due, payee=payee)
        before = _balances(migrated_engine)

        stats = _run(client)

        assert _balances(migrated_engine) == before
        settled = stats["rule_confirmed"] + stats["auto_matched"]
        assert settled == (0 if option == "recommend" else 3), stats
        again = _run(client)
        assert again["rule_confirmed"] + again["auto_matched"] + again["proposed"] == 0, again
        assert _balances(migrated_engine) == before


# --------------------------------------------------------------------------
# Migration 0091: the old setting maps onto the option once
# --------------------------------------------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_auto_match WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_auto_match"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_auto_match"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _stored(engine: sa.Engine) -> dict[str, Any]:
    with engine.connect() as conn:
        return {
            key: value
            for key, value in conn.execute(
                sa.text(
                    "SELECT key, value FROM app_settings"
                    " WHERE key IN ('auto_match', 'transfer_auto_link')"
                )
            ).all()
        }


@pytest.mark.parametrize(
    ("stored", "env", "expected"),
    [
        (False, None, {"auto_match": "recommend"}),
        (True, None, {}),
        (True, "false", {}),  # a stored row wins over the environment
        (None, "false", {"auto_match": "recommend"}),
        (None, "0", {"auto_match": "recommend"}),
        (None, "true", {}),
        (None, None, {}),
    ],
)
def test_migration_maps_the_old_setting_once(
    scratch_db: tuple[Config, sa.Engine],
    monkeypatch: pytest.MonkeyPatch,
    stored: bool | None,
    env: str | None,
    expected: dict[str, Any],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0090")
    with engine.begin() as conn:
        if stored is not None:
            conn.execute(
                sa.text(
                    "INSERT INTO app_settings (key, value)"
                    " VALUES ('transfer_auto_link', CAST(:v AS jsonb))"
                ),
                {"v": "true" if stored else "false"},
            )
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Checking', 'checking', false, CAST('assets.checking' AS ltree))"
                " RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO schedules (account_id, rrule, dtstart, amount_type, amount,"
                " source, name_enc, auto_confirm)"
                " VALUES (:a, 'FREQ=MONTHLY', DATE '2026-01-01', 'fixed', -180, 'manual',"
                " CAST('\\x00' AS bytea), 'ask')"
            ),
            {"a": account},
        )
    if env is None:
        monkeypatch.delenv("PURSER_TRANSFER_AUTO_LINK", raising=False)
    else:
        monkeypatch.setenv("PURSER_TRANSFER_AUTO_LINK", env)

    command.upgrade(cfg, "0091")

    assert _stored(engine) == expected
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT amount_match FROM schedules")).scalar_one() == "exact"
    command.downgrade(cfg, "0090")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT auto_confirm FROM schedules")).scalar_one() == "ask"
    assert _stored(engine) == ({"transfer_auto_link": False} if expected else {})


# --------------------------------------------------------------------------
# Review of #1089: the machine [account] answer, switching back, old names
# --------------------------------------------------------------------------


class TestMachineAccountAnswers:
    """A categorize rule or an AI answer naming a real account converts the
    row to a transfer; under "Recommend" one that would merge it with
    another bank row counts as no answer, and the pair waits as its card."""

    def test_a_rule_naming_the_card_leaves_the_pair_to_its_card(
        self,
        accounts: None,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        _recommend(client)
        out_id, in_id = _pair(client, migrated_engine, "250.00", 3, 2)
        _categorize_rule(client, "web debit", f"[{CARD}]")

        stats = _categorize_pass()

        assert stats["rule"] == 0
        assert _merged_into(migrated_engine, out_id) is None
        assert _merged_into(migrated_engine, in_id) is None
        _pass()
        (card,) = _cards(client, "open")
        assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (out_id, in_id)

    def test_a_target_with_no_feed_still_converts_under_recommend(
        self,
        accounts: None,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """No bank row will ever come for an account with no feed (cash, a
        loan kept by hand), so the rule's answer converts the row as before."""
        _recommend(client)
        out_id = _imported(client, migrated_engine, CHECKING, "-250.00", _ago(3), payee="WEB DEBIT")
        _categorize_rule(client, "web debit", f"[{CARD}]")

        assert _categorize_pass()["rule"] == 1
        from tests.test_transfer_pair_suggestions import _head, _tx

        assert _tx(client, _head(out_id))["is_transfer"] is True

    def test_when_certain_the_same_rule_merges_the_pair(
        self,
        accounts: None,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        out_id, in_id = _pair(client, migrated_engine, "250.00", 3, 2)
        _categorize_rule(client, "web debit", f"[{CARD}]")
        assert _categorize_pass()["rule"] == 1
        merged = _merged_into(migrated_engine, in_id)
        assert merged is not None and _merged_into(migrated_engine, out_id) is not None

    def test_an_ai_answer_naming_the_card_is_refused_and_says_why(
        self,
        accounts: None,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        import uuid

        from purser import appsettings, categorize, db, transfers
        from purser.ai_providers import Suggestion
        from purser.models import Transaction

        out_id, _ = _pair(client, migrated_engine, "250.00", 3, 2)
        answer = Suggestion(category_path=f"[{CARD}]", confidence=0.99, model="synthetic")
        with db.get_sessionmaker()() as session:
            row = session.get(Transaction, uuid.UUID(out_id))
            assert row is not None
            settings = appsettings.effective()
            assert (
                categorize._judge(
                    session, settings, row, answer, transfers.SuppressedPairs()
                ).category
                is not None
            )
        _recommend(client)
        with db.get_sessionmaker()() as session:
            row = session.get(Transaction, uuid.UUID(out_id))
            assert row is not None
            verdict = categorize._judge(
                session, appsettings.effective(), row, answer, transfers.SuppressedPairs()
            )
        assert verdict.category is None
        assert verdict.reason is not None and "Recommend" in verdict.reason


class TestSwitchingBack:
    def test_a_held_back_card_settles_at_the_next_pass(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """Under Recommend a fixed bill's certain pair waits with the reason
        "recommend"; back on "when certain", the next pass settles it, and no
        card is left saying matching is set to Recommend."""
        _recommend(client)
        schedule = _schedule(client, amount_type="fixed", estimate_basis=None)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.00", due)
        assert _run(client)["proposed"] == 1
        assert _match_row(migrated_engine, posted).review_reason == "recommend"

        assert client.delete("/config/auto_match").status_code == 200
        stats = _run(client)

        assert stats["auto_matched"] == 1, stats
        assert _match_row(migrated_engine, posted).state == "confirmed"
        assert _open_cards(client) == []
        assert _run(client)["auto_matched"] == 0

    def test_a_returned_card_stays_with_the_person(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """A pair a person sent back to review is theirs, whatever the option."""
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.00", due)
        assert _run(client)["rule_confirmed"] == 1
        match = _match_row(migrated_engine, posted)
        assert client.post(f"/matching/{match.id}/review").status_code == 200
        assert _run(client)["rule_confirmed"] == 0
        assert _match_row(migrated_engine, posted).review_reason == "returned"


class TestOldNamesRefused:
    def test_rest_refuses_the_old_schedule_fields(
        self,
        seeded: None,  # noqa: F811
        client: TestClient,
    ) -> None:
        schedule = _schedule(client)
        patched = client.patch(
            f"/schedules/{schedule['id']}",
            json={"auto_confirm": "within", "auto_confirm_percent": "5"},
        )
        assert patched.status_code == 422, patched.text
        created = client.post(
            "/schedules",
            json={
                "account": "assets.checking",
                "category": "expenses.utilities",
                "rrule": "FREQ=MONTHLY",
                "dtstart": schedule["dtstart"],
                "amount": "-50.00",
                "payee": "Other Payee",
                "auto_confirm_days": 2,
            },
        )
        assert created.status_code == 422, created.text
        assert client.get(f"/schedules/{schedule['id']}").json()["amount_match"] == "exact"


def test_migration_keeps_tolerances_and_checks_them(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """``within`` and ``any`` schedules keep their tolerance and days through
    0091 and back; the new checks refuse what the rule cannot hold."""
    cfg, engine = scratch_db
    command.upgrade(cfg, "0090")
    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Checking', 'checking', false, CAST('assets.checking' AS ltree))"
                " RETURNING id"
            )
        ).scalar_one()
        for mode, amount, percent, days in (
            ("within", "5.0000", None, 5),
            ("within", None, "2.50", 1),
            ("any", None, None, 2),
        ):
            conn.execute(
                sa.text(
                    "INSERT INTO schedules (account_id, rrule, dtstart, amount_type, amount,"
                    " source, name_enc, auto_confirm, auto_confirm_amount,"
                    " auto_confirm_percent, auto_confirm_days)"
                    " VALUES (:a, 'FREQ=MONTHLY', DATE '2026-01-01', 'fixed', -180, 'manual',"
                    " CAST('\\x00' AS bytea), :m, :amt, :pct, :d)"
                ),
                {"a": account, "m": mode, "amt": amount, "pct": percent, "d": days},
            )
    command.upgrade(cfg, "0091")
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT amount_match, within_amount::text, within_percent::text, match_days"
                " FROM schedules ORDER BY match_days DESC"
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        ("within", "5.0000", None, 5),
        ("any", None, None, 2),
        ("within", None, "2.50", 1),
    ]
    for bad in (
        "amount_match = 'ask'",
        "within_amount = 1 WHERE amount_match = 'any'",
        "within_amount = NULL, within_percent = NULL WHERE amount_match = 'within'",
        "match_days = 6",
        "within_percent = 0 WHERE within_percent IS NOT NULL",
    ):
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
            conn.execute(sa.text(f"UPDATE schedules SET {bad}"))
    command.downgrade(cfg, "0090")
    with engine.connect() as conn:
        back = conn.execute(
            sa.text(
                "SELECT auto_confirm, auto_confirm_amount::text, auto_confirm_percent::text,"
                " auto_confirm_days FROM schedules ORDER BY auto_confirm_days DESC"
            )
        ).all()
    assert [tuple(r) for r in back] == [tuple(r) for r in rows]
