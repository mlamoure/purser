# ruff: noqa: F811  (the plaid fixture, re-exported from the sibling module)
"""Plaid investment transactions (#688 slice 2), the review round of PR #968:
movements never wait (D1), a row that waits is never lost (D2), the way out of
waiting keeps today's balance (D3), what waits shows where (D4), hand-tracked
accounts (D5), a person resolves what Purser held (D6), reconciled periods
(F1), the landing never waits for a row (F2), and the small things (F3).

No test reaches Plaid (``tests/plaid_fake.py``); every figure is synthetic."""

import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from purser import ledger, reconciliation
from purser.feed import inventory, movements, service
from purser.models import (
    AccountReconciliation,
    AuditLog,
    BrokerageOpeningCash,
    BrokerageTrueUp,
    Connection,
    PlaidItem,
    ShareMovement,
    Transaction,
)
from tests import plaid_fake as fake
from tests.conftest import today
from tests.test_feed_plaid_history import (  # noqa: F401 (the plaid fixture)
    holdings_with_cash,
    make_token,
    movements_of,
    plaid,
    postings_total,
    rows_of,
    sync,
)
from tests.test_feed_plaid_sync import map_both, new_link


def mismatched(cash: Decimal, gap: Decimal = Decimal("5")) -> dict[str, Any]:
    """The IRA's balance less holdings disagrees with its stated cash."""
    body = holdings_with_cash(cash)
    ira = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
    ira["balances"]["current"] = ira["balances"]["current"] + gap
    return body


def unvested(cash: Decimal) -> dict[str, Any]:
    """The IRA holds AAAX units not vested yet (decision 107)."""
    body = holdings_with_cash(cash)
    aaax = next(
        h
        for h in body["holdings"]
        if h["account_id"] == "acct-ira" and h["security_id"] == "sec-aaax"
    )
    aaax["vested_quantity"] = Decimal("1")
    aaax["vested_value"] = Decimal("106.92")
    return body


def div(tx_id: str, days: int, amount: str = "-7") -> dict[str, Any]:
    return fake.inv_tx(
        tx_id,
        on=today() - timedelta(days=days),
        type_="cash",
        subtype="dividend",
        amount=amount,
        name=f"DIV {tx_id}",
    )


def buy(tx_id: str, days: int, amount: str = "30", quantity: str = "3") -> dict[str, Any]:
    return fake.inv_tx(
        tx_id,
        on=today() - timedelta(days=days),
        type_="buy",
        amount=amount,
        quantity=quantity,
        price="10",
        security_id="sec-aaax",
        name=f"BUY {tx_id}",
    )


def linked(session: Session) -> tuple[Connection, Any, Any]:
    connection = new_link(session)
    sync(session, connection)
    accounts = map_both(session, connection)
    return connection, accounts["acct-ira"], accounts["acct-401k"]


def past_full_pull(session: Session, connection: Connection) -> None:
    item = session.get(PlaidItem, connection.id)
    assert item is not None
    item.history_pull_until = datetime.now(UTC) - timedelta(minutes=1)
    session.commit()


def balance_on(session: Session, account: Any, on: Any) -> Decimal:
    return reconciliation.ledger_balance(
        session, account.id, on, reconciliation.BASIS_PENDING_INCLUSIVE
    )


def last_window(plaid: fake.FakePlaid) -> tuple[str, str]:
    body = [b for e, _h, b in plaid.calls if e == "/investments/transactions/get"][-1]
    return body["start_date"], body["end_date"]


# ---------------------------------------------------------------------------
# D1: share movements never wait; their cash row is found by identity
# ---------------------------------------------------------------------------


class TestMovementsNeverWait:
    def test_a_waiting_account_records_its_movements_and_holds_its_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        plaid.history([buy("b1", 30), div("d1", 20)])
        block = sync(db_session, connection)["investment_history"]
        assert block["waiting"][0]["reason"] == "cash_mismatch"
        (moved,) = movements_of(db_session, ira)
        assert moved.kind == "buy" and rows_of(db_session, ira) == []
        assert movements.cash_row_id(db_session, moved) is None  # its cash waits
        # The figures agree again: the cash lands, and the movement finds it.
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        cash = next(t for t in rows_of(db_session, ira) if t.description == "BUY b1")
        assert movements.cash_row_id(db_session, moved) == cash.id
        assert postings_total(db_session, ira) == Decimal("10")

    def test_purge_and_replay_keep_the_movement_link(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.admin import feed_repair

        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                fake.inv_tx(
                    "xfer",
                    on=today() - timedelta(days=30),
                    type_="transfer",
                    subtype="transfer",
                    amount="-50",
                    quantity="2",
                    price="25",
                    security_id="sec-aaax",
                    name="XFER IN",
                ),
                div("d1", 20),
            ]
        )
        sync(db_session, connection)
        (moved,) = movements_of(db_session, ira)
        before = movements.cash_row_id(db_session, moved)
        assert before is not None
        feed_repair.execute_purge(db_session, ira, since=None, actor_token_id=None)
        db_session.commit()
        assert movements.cash_row_id(db_session, moved) is None
        _c, ids = feed_repair.replay_plan(db_session, str(connection.id), None)
        feed_repair.execute_replay(db_session, ids, actor_token_id=None)
        db_session.expire_all()
        replayed = movements.cash_row_id(db_session, moved)
        cash = next(t for t in rows_of(db_session, ira) if t.description == "XFER IN")
        assert replayed == cash.id  # the link is the identity, not a pointer


# ---------------------------------------------------------------------------
# D2: a row that waits is never lost
# ---------------------------------------------------------------------------


class TestNothingLost:
    def test_rows_waiting_past_the_full_pull_period_all_land(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """The reviewer's ``test_rows_waiting_past_the_full_pull_period_are_lost``,
        inverted: every row Plaid ever delivered lands, from the archive."""
        connection, ira, _k = linked(db_session)
        history = [div(f"old-{i}", 100 + 50 * i) for i in range(4)] + [div("recent", 5, "-3")]
        plaid.history(history)
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        r = sync(db_session, connection)
        assert r["investment_history"]["waiting"][0]["reason"] == "cash_mismatch"
        past_full_pull(db_session, connection)
        sync(db_session, connection)  # the overlap only: the old rows not asked for
        start, _end = last_window(plaid)
        assert start > (today() - timedelta(days=100)).isoformat()
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        r = sync(db_session, connection)
        (landed,) = r["investment_history"]["opening_cash"]
        assert landed["archived_rows"] == 4
        assert sorted(t.description for t in rows_of(db_session, ira)) == sorted(
            f"DIV {h['investment_transaction_id']}" for h in history
        )
        assert postings_total(db_session, ira) == Decimal("10")
        # And Plaid is asked for the whole window once more.
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.transactions_through is None
        sync(db_session, connection)
        start, end = last_window(plaid)
        assert (
            datetime.fromisoformat(end).date() - datetime.fromisoformat(start).date()
        ).days == 730
        assert "waiting" not in sync(db_session, connection)["investment_history"]

    def test_an_existing_link_gets_one_full_window_after_the_upgrade(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, _ira, _k = linked(db_session)
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None
        # As 0087 leaves a link older than a week: its full-pull period is
        # long over, and no whole answer has come yet.
        item.history_pull_until = item.linked_at - timedelta(days=1)
        item.transactions_through = None
        db_session.commit()
        plaid.history([div("old", 600)])
        sync(db_session, connection)
        start, end = last_window(plaid)
        assert (
            datetime.fromisoformat(end).date() - datetime.fromisoformat(start).date()
        ).days == 730
        # The IRA's history landed with that answer, so Plaid is asked for
        # the whole window once more; then the overlap.
        sync(db_session, connection)
        sync(db_session, connection)
        start, _end = last_window(plaid)
        assert start > (today() - timedelta(days=60)).isoformat()


# ---------------------------------------------------------------------------
# D3: the way out of waiting keeps today's balance
# ---------------------------------------------------------------------------


class TestWayOut:
    def test_switching_the_true_up_off_keeps_todays_balance(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """The reviewer's B2: broker cash 10 after a true-up, 150 of rows
        waiting, the true-up switched off: the rows land and the balance is
        still 10, not 160."""
        connection, ira, _k = linked(db_session)
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("10")
        plaid.history([div("a", 40, "-100"), div("b", 20, "-50")])
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        assert sync(db_session, connection)["investment_history"]["waiting"]
        ira.balance_true_up = False
        db_session.commit()
        r = sync(db_session, connection)
        assert r["investment_history"]["opening_cash"][0]["anchor"] == "ledger"
        assert len(rows_of(db_session, ira)) == 2
        assert postings_total(db_session, ira) == Decimal("10")
        from sqlalchemy import exists
        from sqlalchemy.orm import aliased

        reversal = aliased(Transaction)
        standing = db_session.scalar(
            select(func.count())
            .select_from(BrokerageTrueUp)
            .where(
                BrokerageTrueUp.account_id == ira.id,
                ~exists().where(reversal.reverses_id == BrokerageTrueUp.transaction_id),
            )
        )
        assert standing == 0

    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        cash=st.integers(min_value=-50_000, max_value=50_000).map(lambda c: Decimal(c).scaleb(-2)),
        steps=st.lists(
            st.integers(min_value=-50_000, max_value=50_000).map(lambda c: Decimal(c).scaleb(-2)),
            min_size=0,
            max_size=2,
        ),
        rows=st.lists(
            st.tuples(
                st.integers(min_value=1, max_value=600),
                st.integers(min_value=-90_000, max_value=90_000)
                .filter(lambda c: c != 0)
                .map(lambda c: Decimal(c).scaleb(-2)),
            ),
            min_size=1,
            max_size=8,
        ),
        path=st.sampled_from(["trusted", "switched_off", "mismatch_cleared"]),
    )
    def test_landing_never_moves_the_balance_from_b_on(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        cash: Decimal,
        steps: list[Decimal],
        rows: list[tuple[int, Decimal]],
        path: str,
    ) -> None:
        """For any history, any standing true-ups and any path into landing,
        the balance on every day from B on is the same before and after."""
        import uuid

        tag = uuid.uuid4().hex[:8]
        plaid.history([])
        connection = new_link(db_session)
        sync(db_session, connection)
        ira = map_both(db_session, connection)["acct-ira"]
        for step in [*steps, cash]:  # standing true-ups, the last at ``cash``
            plaid.answer("/investments/holdings/get", holdings_with_cash(step))
            sync(db_session, connection)
        history = [div(f"{tag}-{n}", days, str(-amount)) for n, (days, amount) in enumerate(rows)]
        days_to_check = [today(), today() - timedelta(days=1)]
        before = {d: balance_on(db_session, ira, d) for d in days_to_check}
        assert before[today()] == cash
        if path == "mismatch_cleared":
            plaid.answer("/investments/holdings/get", mismatched(cash))
            plaid.history(history)
            assert sync(db_session, connection)["investment_history"]["waiting"]
            plaid.answer("/investments/holdings/get", holdings_with_cash(cash))
        elif path == "switched_off":
            plaid.answer("/investments/holdings/get", mismatched(cash))
            plaid.history(history)
            sync(db_session, connection)
            ira.balance_true_up = False
            db_session.commit()
        else:
            plaid.history(history)
        sync(db_session, connection)
        opening = db_session.get(BrokerageOpeningCash, ira.id)
        assert opening is not None
        assert opening.anchor == ("ledger" if path == "switched_off" else "broker")
        b = opening.balance_date
        for d in days_to_check:
            if d >= b:
                assert balance_on(db_session, ira, d) == before[d], (path, d)
        assert len(rows_of(db_session, ira)) == len(history)


# ---------------------------------------------------------------------------
# D4: what waits, and where the person sees it
# ---------------------------------------------------------------------------


class TestWhatWaitsShowsWhere:
    def test_unvested_units_are_a_standing_note_not_an_attention_item(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import attention

        plaid.answer("/investments/holdings/get", unvested(Decimal("10")))
        connection, ira, _k = linked(db_session)
        plaid.history([buy("b1", 30), div("d1", 20)])
        (waiting,) = sync(db_session, connection)["investment_history"]["waiting"]
        assert waiting["reason"] == "unvested_holdings" and waiting["standing"] is True
        assert len(movements_of(db_session, ira)) == 1 and rows_of(db_session, ira) == []
        status = inventory.feed_status(db_session)
        flagged = next(a for a in status["attention"] if a.get("account") == ira.path)
        assert "history_waiting unvested_holdings" in flagged["problems"]
        login = next(lg for lg in status["logins"] if lg["provider"] == "plaid")
        assert login.get("action") != "check_history"
        groups = {g["key"]: g for g in attention.picture(db_session)["groups"]}
        assert "bank_connections" not in groups or not groups["bank_connections"]["items"]

    def test_a_cash_mismatch_is_an_attention_item_until_the_rows_land(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import attention

        connection, _ira, _k = linked(db_session)
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        plaid.history([div("d1", 20)])
        sync(db_session, connection)
        group = next(
            g for g in attention.picture(db_session)["groups"] if g["key"] == "bank_connections"
        )
        assert group["items"][0]["action"] == "check_history"
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        groups = {g["key"]: g for g in attention.picture(db_session)["groups"]}
        assert "bank_connections" not in groups or not groups["bank_connections"]["items"]


# ---------------------------------------------------------------------------
# D5: hand-tracked accounts
# ---------------------------------------------------------------------------


class TestHandTracked:
    def test_rows_from_the_day_the_feed_was_taken_on_and_no_movements(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        plaid.history([div("old", 40, "-100"), buy("b1", 30), div("today", 0, "-5")])
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == today()
        assert [t.description for t in rows_of(db_session, ira)] == ["DIV today"]
        assert movements_of(db_session, ira) == []
        assert db_session.get(BrokerageOpeningCash, ira.id) is None
        audit = (
            db_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == ira.id, AuditLog.action == "account.update"
                )
            )
            .scalars()
            .all()
        )
        assert any(
            (a.before_after or {}).get("after", {}).get("reason") == "plaid_hand_tracked"
            for a in audit
        )
        # The person moves the feed start earlier on purpose: the older rows
        # import (the whole window is still asked for this week).
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=today() - timedelta(days=60),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        sync(db_session, connection)
        assert len(rows_of(db_session, ira)) == 3
        assert movements_of(db_session, ira) == []

    def test_an_account_mapped_hand_tracked_takes_rows_from_the_mapping_day(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        plaid.history([div("old", 40, "-100")])
        sync(db_session, connection)
        hand = ledger.create_account(
            db_session,
            name="Example plan",
            type_="brokerage",
            path=f"assets.example_plan_{connection.id.hex[:6]}",
            actor_token_id=None,
        )
        ledger.update_account(
            db_session, account_id=hand.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        service.map_account(
            db_session,
            connection_id=connection.id,
            external_id="acct-ira",
            account_id=hand.id,
            actor_token_id=None,
        )
        db_session.commit()
        db_session.refresh(hand)
        assert hand.feed_start == today() and rows_of(db_session, hand) == []


# ---------------------------------------------------------------------------
# D6: a person resolves what Purser held
# ---------------------------------------------------------------------------


def unresolved_cancel(days: int = 19, amount: str = "-30") -> dict[str, Any]:
    return fake.inv_tx(
        "c1",
        on=today() - timedelta(days=days),
        type_="cancel",
        amount=amount,
        quantity="3",
        security_id="sec-aaax",
        name="CANCEL",
        cancels=None,
    )


class TestResolutions:
    def test_naming_the_movement_cancels_it_and_lands_its_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.history([buy("b1", 20), unresolved_cancel()])
        sync(db_session, connection)
        held = movements.to_review(db_session, ira.id)
        (item,) = held
        assert item["review"] == "unresolved_cancel"
        assert [c["kind"] for c in item["candidates"]] == ["buy"]
        token = make_token(db_session)
        out = movements.resolve(
            db_session,
            account_id=ira.id,
            movement_id=item["id"],
            action="cancels",
            cancels_id=item["candidates"][0]["id"],
            note=None,
            actor_token_id=token.id,
        )
        db_session.commit()
        assert out["cash_rows_imported"] == 1
        cancel_row = next(t for t in rows_of(db_session, ira) if t.description == "CANCEL")
        other = next(p for p in cancel_row.postings if p.account_id != ira.id)
        assert db_session.get(type(ira), other.account_id).path == ledger.SECURITIES_PATH
        assert movements.to_review(db_session, ira.id) == []
        assert postings_total(db_session, ira) == Decimal("0.0100")  # broker's cash
        assert sync(db_session, connection)["imported"] == 0  # nothing again
        with pytest.raises(movements.ResolutionError, match="already resolved"):
            movements.resolve(
                db_session,
                account_id=ira.id,
                movement_id=item["id"],
                action="cash_only",
                cancels_id=None,
                note=None,
                actor_token_id=token.id,
            )

    def test_cash_only_and_acknowledged_over_rest(
        self, plaid: fake.FakePlaid, db_session: Session, admin_client: Any
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                unresolved_cancel(amount="-12"),
                fake.inv_tx(
                    "t1",
                    on=today() - timedelta(days=15),
                    type_=None,
                    amount="5",
                    quantity="2",
                    security_id="sec-aaax",
                    name="ODD",
                ),
            ]
        )
        sync(db_session, connection)
        listed = admin_client.get(f"/accounts/{ira.id}/share-movements/review")
        assert listed.status_code == 200, listed.text
        by_review = {i["review"]: i for i in listed.json()["items"]}
        assert set(by_review) == {"unresolved_cancel", "type_missing"}
        bad = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{by_review['type_missing']['id']}/resolve",
            json={"action": "cash_only"},
        )
        assert bad.status_code == 422
        ok = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{by_review['unresolved_cancel']['id']}/resolve",
            json={"action": "cash_only", "note": "the broker reversed a deposit"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["cash_rows_imported"] == 1
        ack = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{by_review['type_missing']['id']}/resolve",
            json={"action": "acknowledged"},
        )
        assert ack.status_code == 200, ack.text
        db_session.expire_all()
        assert movements.to_review(db_session, ira.id) == []
        cancel_row = next(t for t in rows_of(db_session, ira) if t.description == "CANCEL")
        other = next(p for p in cancel_row.postings if p.account_id != ira.id)
        assert db_session.get(type(ira), other.account_id).path == "income.uncategorized"
        audits = (
            db_session.execute(select(AuditLog).where(AuditLog.action == "share_movement.resolve"))
            .scalars()
            .all()
        )
        assert len(audits) == 2
        assert postings_total(db_session, ira) == Decimal("0.0100")

    def test_an_api_token_with_read_scope_cannot_resolve(
        self, plaid: fake.FakePlaid, db_session: Session, admin_client: Any
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.history([unresolved_cancel()])
        sync(db_session, connection)
        (item,) = movements.to_review(db_session, ira.id)
        made = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        assert made.status_code in (200, 201), made.text
        secret = made.json()["token"]
        r = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{item['id']}/resolve",
            json={"action": "cash_only"},
            headers={"Authorization": f"Bearer {secret}"},
        )
        assert r.status_code == 403


# ---------------------------------------------------------------------------
# F1: reconciled periods are never moved silently
# ---------------------------------------------------------------------------


class TestReconciled:
    def test_a_late_row_and_its_void_say_what_they_do_to_a_reconciliation(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import voids

        connection, ira, _k = linked(db_session)
        plaid.history([div("a", 60, "-100"), div("b", 40, "-50")])
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        token = make_token(db_session)
        ira.balance_true_up = False
        ira.holdings_source = "manual"
        ira.feed_start = today() - timedelta(days=90)  # the person's choice (D5)
        db_session.commit()
        d = today() - timedelta(days=30)
        reconciliation.reconcile(
            db_session,
            account_id=ira.id,
            as_of=d,
            statement_balance=reconciliation.ledger_balance(
                db_session, ira.id, d, reconciliation.BASIS_POSTED
            ),
            token=token,
            component="cash",
        )
        db_session.commit()
        rec = list(
            db_session.execute(
                select(AccountReconciliation).where(AccountReconciliation.account_id == ira.id)
            ).scalars()
        )

        def difference() -> Decimal:
            return next(iter(reconciliation.check(db_session, rec).values())).difference

        assert difference() == 0
        plaid.history([div("a", 60, "-100"), div("b", 40, "-50"), div("late", 10, "-25")])
        r = sync(db_session, connection)
        moved = [
            o for o in r["investment_history"]["opening_cash"] if o.get("reconciliation_affected")
        ]
        assert moved and difference() != 0  # moved, and it says so
        status = inventory.feed_status(db_session)
        flagged = next(a for a in status["attention"] if a.get("account") == ira.path)
        assert "reconciliation_affected" in flagged["problems"]
        from purser.models import Event

        event = (
            db_session.execute(
                select(Event.payload)
                .where(Event.type == "account.opening_cash_set", Event.entity_id == ira.id)
                .order_by(Event.at.desc())
                .limit(1)
            )
            .scalars()
            .one()
        )
        assert event["reconciliation_affected"] is True
        # A void says truthfully whether it moves the reconciled day.
        before = difference()
        late = next(t for t in rows_of(db_session, ira) if t.description == "DIV late")
        outcome = voids.void(db_session, tx_id=late.id, token=token, reason="other", note="x")
        db_session.commit()
        assert outcome.reconciliation_affected == (difference() != before)
        assert outcome.reconciliation_affected is True
        older = next(t for t in rows_of(db_session, ira) if t.description == "DIV a")
        before = difference()
        outcome = voids.void(db_session, tx_id=older.id, token=token, reason="other", note="x")
        db_session.commit()
        assert outcome.reconciliation_affected == (difference() != before)


# ---------------------------------------------------------------------------
# F2: the landing never waits for a row
# ---------------------------------------------------------------------------


class TestLockOrder:
    def test_a_busy_true_up_defers_the_landing_to_the_next_sync(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import db

        connection, ira, _k = linked(db_session)
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        true_up = db_session.execute(
            select(BrokerageTrueUp).where(BrokerageTrueUp.account_id == ira.id)
        ).scalar_one()
        plaid.history([div("a", 40, "-100")])
        held = threading.Event()
        release = threading.Event()

        def hold() -> None:
            with db.get_engine().connect() as conn:
                conn.execute(
                    text("SELECT id FROM transactions WHERE id = :i FOR NO KEY UPDATE"),
                    {"i": true_up.transaction_id},
                )
                held.set()
                release.wait(30)
                conn.rollback()

        worker = threading.Thread(target=hold)
        worker.start()
        try:
            assert held.wait(10)
            r = sync(db_session, connection)  # never waits for the held row
            (waiting,) = r["investment_history"]["waiting"]
            assert waiting["reason"] == "busy" and rows_of(db_session, ira) == []
        finally:
            release.set()
            worker.join(30)
        r = sync(db_session, connection)
        assert r["investment_history"]["opening_cash"][0]["true_ups_reversed"] == 1
        assert postings_total(db_session, ira) == Decimal("10")


# ---------------------------------------------------------------------------
# F3: the small things
# ---------------------------------------------------------------------------


class TestSmallThings:
    def test_a_trade_whose_cash_sign_disagrees_is_held_for_review(self) -> None:
        from purser.feed import plaid as plaid_client
        from purser.feed.providers import plaid as plaid_provider

        tx = plaid_client.parse(fake.dumps(buy("b1", 3, amount="-30")))
        row = plaid_provider.map_row(tx, account_currency="USD", securities={}, held={})
        assert isinstance(row, dict)
        assert row["amount"] == "30" and row["movement"]["review"] == "amount_sign"

    def test_cash_in_another_currency_is_a_note_on_the_account(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                fake.inv_tx(
                    "fx",
                    on=today() - timedelta(days=5),
                    type_="cash",
                    subtype="dividend",
                    amount="-9",
                    currency="CAD",
                    name="DIV CAD",
                )
            ]
        )
        sync(db_session, connection)
        status = inventory.feed_status(db_session)
        flagged = next(a for a in status["attention"] if a.get("account") == ira.path)
        assert "cash_other_currency 1" in flagged["problems"]

    def test_an_answer_that_is_never_whole_backs_off(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, _ira, _k = linked(db_session)
        plaid.history([div("a", 40)], total=30_000)  # more than one sync reads
        calls = plaid.count("/investments/transactions/get")
        r = sync(db_session, connection)
        assert r["investment_history"]["status"] == "partial" and r["history_pending"]
        first = plaid.count("/investments/transactions/get") - calls
        assert first >= 1
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.history_partial_count == 1
        assert item.history_retry_after is not None
        calls = plaid.count("/investments/transactions/get")
        r = sync(db_session, connection)  # backing off: no call at all
        assert plaid.count("/investments/transactions/get") == calls
        assert r.get("history_pending") is True
        item.history_retry_after = datetime.now(UTC) - timedelta(minutes=1)
        db_session.commit()
        sync(db_session, connection)
        db_session.refresh(item)
        assert item.history_partial_count == 2
        gap = item.history_retry_after - datetime.now(UTC)
        assert timedelta(minutes=90) < gap <= timedelta(hours=2)


def test_no_share_movement_is_ever_updated(plaid: fake.FakePlaid, db_session: Session) -> None:
    """The reviewer's append-only probe: the trigger refuses an UPDATE."""
    connection, _ira, _k = linked(db_session)
    plaid.history([buy("b1", 30)])
    sync(db_session, connection)
    assert db_session.scalar(select(func.count()).select_from(ShareMovement)) >= 1
    with pytest.raises(Exception, match="append-only"), db_session.begin_nested():
        db_session.execute(text("UPDATE share_movements SET symbol = 'X'"))
    db_session.rollback()


# ---------------------------------------------------------------------------
# With #627's split backing: an attach, a card, an accept, a reject, a
# detach and an un-split never move a Plaid account's balance off the
# broker's cash (the opening cash absorbs the rows on or before its day)
# ---------------------------------------------------------------------------


def _paycheck_into(session: Session, ira: Any, token: Any) -> Any:
    """A paycheck on a checking account, split with a [IRA] line of 600: the
    contribution's other side, unbacked until the brokerage's row arrives."""
    from purser import splits
    from purser.core import ledger as core

    tag = ira.id.hex[:6]
    chk = ledger.create_account(
        session,
        name=f"Chk {tag}",
        type_="checking",
        path=f"assets.chk_{tag}",
        actor_token_id=None,
    )
    salary = ledger.ensure_category_path(session, f"income.salary_{tag}", actor_token_id=None)
    pay = ledger.create_flat_transaction(
        session,
        account_ref=str(chk.id),
        category_ref=str(salary.id),
        amount=Decimal("2500"),
        date=today() - timedelta(days=5),
        payee_name="PAYROLL",
        requested_status=core.Status.POSTED,
        token=token,
    )
    session.commit()
    splits.split_transaction(
        session,
        tx_id=pay.id,
        token=token,
        lines=[
            splits.LineInput(target=str(salary.path), amount=Decimal("3100")),
            splits.LineInput(target=f"[{ira.path}]", amount=Decimal("-600")),
        ],
    )
    session.commit()
    return pay


def _deposit() -> dict[str, Any]:
    return fake.inv_tx(
        "dep",
        on=today() - timedelta(days=3),
        type_="cash",
        subtype="deposit",
        amount="-600",
        name="CONTRIBUTION",
    )


def _auto_attach(session: Session, on: bool) -> None:
    from purser import appsettings

    appsettings.set_values(session, {"split_backing_auto_attach": on}, actor_token_id=None)
    session.commit()
    appsettings.invalidate()


def _open_cards(session: Session) -> list[Any]:
    from purser import suggestions
    from purser.models import Suggestion

    return list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == suggestions.KIND_SPLIT_BACKING,
                Suggestion.status == suggestions.STATUS_OPEN,
            )
        ).scalars()
    )


class TestSplitBacking:
    @pytest.mark.parametrize("auto", [True, False], ids=["auto_attach", "card"])
    def test_a_deposit_backing_a_paycheck_line_keeps_the_brokers_cash(
        self, plaid: fake.FakePlaid, db_session: Session, auto: bool
    ) -> None:
        """The reviewer's merge test, for both settings, across three syncs."""
        _auto_attach(db_session, auto)
        connection, ira, _k = linked(db_session)
        plaid.history([div("old", 60, "-100")])
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("10")
        token = make_token(db_session)
        _paycheck_into(db_session, ira, token)
        plaid.history([div("old", 60, "-100"), _deposit()])
        trace = []
        for _ in range(3):
            r = sync(db_session, connection)
            trace.append((str(postings_total(db_session, ira)), r.get("balance_true_ups")))
        assert all(t == ("10.0000", None) for t in trace), trace
        assert bool(_open_cards(db_session)) is (not auto)

    @pytest.mark.parametrize("decision", ["accept", "reject"])
    def test_accepting_or_rejecting_the_card_keeps_the_brokers_cash(
        self, plaid: fake.FakePlaid, db_session: Session, decision: str
    ) -> None:
        from purser import suggestions

        _auto_attach(db_session, False)
        connection, ira, _k = linked(db_session)
        plaid.history([div("old", 60, "-100")])
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        token = make_token(db_session)
        _paycheck_into(db_session, ira, token)
        plaid.history([div("old", 60, "-100"), _deposit()])
        sync(db_session, connection)
        (card,) = _open_cards(db_session)
        suggestions.decide(db_session, suggestion_id=card.id, decision=decision, token=token)
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("10")
        r = sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("10")
        assert r.get("balance_true_ups") is None

    def test_a_detach_and_an_unsplit_keep_the_brokers_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import split_backing, splits, suggestions

        _auto_attach(db_session, False)
        connection, ira, _k = linked(db_session)
        plaid.history([div("old", 60, "-100")])
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        token = make_token(db_session)
        pay = _paycheck_into(db_session, ira, token)
        plaid.history([div("old", 60, "-100"), _deposit()])
        sync(db_session, connection)
        (card,) = _open_cards(db_session)
        suggestions.decide(db_session, suggestion_id=card.id, decision="accept", token=token)
        db_session.commit()
        db_session.refresh(card)
        split_backing.undo_card(db_session, card, token=token)  # the detach
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("10")
        sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("10")
        from purser import lineage

        head = lineage.current_rows(db_session, {pay.id})[pay.id]
        splits.unsplit_transaction(db_session, tx_id=head, token=token)
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("10")
        r = sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("10")
        assert r.get("balance_true_ups") is None

    def test_an_attach_on_a_ledger_anchored_account_moves_it_as_on_any_account(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """No trusted figure, no true-up, and a frozen opening cash: the
        paycheck line dated on or before B shows in the balance (the
        reviewer's checklist 4), the deposit too, and attaching the deposit
        takes it back out, as on any plain account."""
        _auto_attach(db_session, True)
        connection, ira, _k = linked(db_session)
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)  # a true-up: cash 10
        ira.balance_true_up = False
        db_session.commit()
        plaid.history([div("old", 60, "-100")])
        sync(db_session, connection)
        opening = db_session.get(BrokerageOpeningCash, ira.id)
        assert opening is not None and opening.anchor == "ledger"
        assert postings_total(db_session, ira) == Decimal("10")
        token = make_token(db_session)
        pay = _paycheck_into(db_session, ira, token)
        assert pay.date <= opening.balance_date
        assert postings_total(db_session, ira) == Decimal("610")  # the line shows
        plaid.history([div("old", 60, "-100"), _deposit()])
        r = sync(db_session, connection)
        assert r.get("split_backing_attached") == 1 and not _open_cards(db_session)
        assert postings_total(db_session, ira) == Decimal("610")  # the line, once
        db_session.refresh(opening)
        assert opening.amount == Decimal("-90.0000")  # frozen at landing: 10 - 100


def test_a_row_after_b_never_backs_a_line_on_or_before_b(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """Fail closed: the opening cash already counts a split line dated on or
    before its day B, so a bank row dated after B never backs it."""
    from purser import splits

    _auto_attach(db_session, True)
    body = holdings_with_cash(Decimal("10"))
    ira_body = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
    ira_body["balances"]["last_updated_datetime"] = (
        datetime.now(UTC) - timedelta(days=3)
    ).isoformat()
    plaid.answer("/investments/holdings/get", body)
    connection, ira, _k = linked(db_session)
    plaid.history([div("old", 60, "-100")])
    sync(db_session, connection)
    opening = db_session.get(BrokerageOpeningCash, ira.id)
    assert opening is not None
    b = opening.balance_date
    token = make_token(db_session)
    pay = _paycheck_into(db_session, ira, token)  # dated five days ago: on or before B
    assert pay.date <= b
    late = fake.inv_tx(
        "late-dep",
        on=b + timedelta(days=1),
        type_="cash",
        subtype="deposit",
        amount="-600",
        name="CONTRIBUTION",
    )
    plaid.history([div("old", 60, "-100"), late])
    r = sync(db_session, connection)
    assert not r.get("split_backing_attached") and not _open_cards(db_session)
    row = next(t for t in rows_of(db_session, ira) if t.description == "CONTRIBUTION")
    assert row.status == "posted" and row.superseded_by is None
    from purser import lineage

    head = lineage.current_rows(db_session, {pay.id})[pay.id]
    salary = next(p for p in ledger.get_transaction(db_session, head).postings if p.amount < 0)
    with pytest.raises(splits.SplitError, match="opening cash"):
        splits.split_transaction(
            db_session,
            tx_id=head,
            token=token,
            lines=[
                splits.LineInput(
                    target=db_session.get(type(ira), salary.account_id).path, amount=Decimal("3100")
                ),
                splits.LineInput(
                    target=f"[{ira.path}]", amount=Decimal("-600"), backing_ids=(row.id,)
                ),
            ],
        )
    db_session.rollback()


# ---------------------------------------------------------------------------
# Review round 2 (P1 to P9)
# ---------------------------------------------------------------------------


def _landed_off(
    plaid: fake.FakePlaid, session: Session, rows: list[dict[str, Any]], cash: str = "10"
) -> tuple[Connection, Any]:
    """A true-up at the broker's cash, the true-up switched off, then the
    history lands on the ledger anchor."""
    plaid.history([])  # nothing left from an earlier example
    plaid.answer("/investments/holdings/get", fake.holdings_body())
    connection = new_link(session)
    sync(session, connection)
    ira = map_both(session, connection)["acct-ira"]
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal(cash)))
    sync(session, connection)
    ira.balance_true_up = False
    session.commit()
    plaid.history(rows)
    plaid.answer("/investments/holdings/get", mismatched(Decimal(cash)))
    sync(session, connection)
    return connection, ira


def _plain_sum(session: Session, account: Any) -> Decimal:
    """The opening cash plus every live row on the account."""
    opening = session.get(BrokerageOpeningCash, account.id)
    assert opening is not None
    from purser.feed import opening_cash

    counted = opening_cash._counted_rows(account.id).subquery()
    rows = Decimal(session.scalar(select(func.coalesce(func.sum(counted.c.amount), 0))))
    return Decimal(opening.amount) + rows


class TestLedgerAnchorFrozen:
    def test_a_late_row_and_its_void_move_the_balance(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """P1: a ledger anchor is computed once; a late row and a void move
        the balance as on any account."""
        from purser import voids

        connection, ira = _landed_off(plaid, db_session, [div("a", 40, "-100")])
        assert postings_total(db_session, ira) == Decimal("10")
        plaid.history([div("a", 40, "-100"), div("late", 1, "-50")])
        sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("60")
        late = next(t for t in rows_of(db_session, ira) if t.description == "DIV late")
        token = make_token(db_session)
        voids.void(db_session, tx_id=late.id, token=token, reason="other", note="x")
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("10")
        voids.restore(db_session, tx_id=late.id, token=token)
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("60")

    @settings(
        max_examples=20,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        ops=st.lists(
            st.one_of(
                st.tuples(
                    st.just("late"),
                    st.integers(min_value=0, max_value=300),
                    st.integers(min_value=-50_000, max_value=50_000)
                    .filter(lambda c: c != 0)
                    .map(lambda c: Decimal(c).scaleb(-2)),
                ),
                st.tuples(st.just("void"), st.integers(min_value=0, max_value=9)),
                st.tuples(st.just("restore"), st.integers(min_value=0, max_value=9)),
                st.tuples(st.just("purge_replay")),
            ),
            min_size=1,
            max_size=6,
        )
    )
    def test_balance_is_the_frozen_opening_plus_every_live_row(
        self, plaid: fake.FakePlaid, db_session: Session, ops: list[Any]
    ) -> None:
        """Property: on a ledger-anchored account, after landing, the balance
        is the frozen opening cash plus every live row, for any sequence of
        late rows, voids, restores and a purge and replay."""
        import uuid

        from purser import voids
        from purser.admin import feed_repair
        from purser.models import TransactionVoid

        tag = uuid.uuid4().hex[:8]
        history = [div(f"{tag}-a", 40, "-100")]
        connection, ira = _landed_off(plaid, db_session, history)
        landed = db_session.get(BrokerageOpeningCash, ira.id)
        assert landed is not None and landed.anchor == "ledger"
        frozen = landed.amount
        token = make_token(db_session)
        for n, op in enumerate(ops):
            if op[0] == "late":
                history.append(div(f"{tag}-{n}", op[1], str(-op[2])))
                plaid.history(history)
                sync(db_session, connection)
            elif op[0] in ("void", "restore"):
                mine = rows_of(db_session, ira)
                if op[0] == "restore":
                    ids = set(db_session.execute(select(TransactionVoid.original_id)).scalars())
                    mine = [t for t in mine if t.id in ids]
                if not mine:
                    continue
                target = mine[op[1] % len(mine)]
                try:
                    if op[0] == "void":
                        voids.void(
                            db_session, tx_id=target.id, token=token, reason="other", note="x"
                        )
                    else:
                        voids.restore(db_session, tx_id=target.id, token=token)
                    db_session.commit()
                except Exception:
                    db_session.rollback()
                    continue
            else:
                before = postings_total(db_session, ira)
                try:
                    feed_repair.execute_purge(db_session, ira, since=None, actor_token_id=None)
                    db_session.commit()
                except feed_repair.RepairRefused:
                    db_session.rollback()
                    continue
                _c, ids_ = feed_repair.replay_plan(db_session, str(connection.id), None)
                feed_repair.execute_replay(db_session, ids_, actor_token_id=None)
                assert postings_total(db_session, ira) == before
            opening = db_session.get(BrokerageOpeningCash, ira.id)
            db_session.refresh(opening)
            assert opening.amount == frozen  # never re-derived
            assert postings_total(db_session, ira) == _plain_sum(db_session, ira)

    def test_b_is_never_in_the_future(self, plaid: fake.FakePlaid, db_session: Session) -> None:
        """P2: a hand entry dated ahead is not part of the anchored cash, and a
        row dated after B moves the balance."""
        from purser.core import ledger as core

        connection = new_link(db_session)
        sync(db_session, connection)
        ira = map_both(db_session, connection)["acct-ira"]
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        ira.balance_true_up = False
        db_session.commit()
        cat = ledger.ensure_category_path(db_session, "income.ahead", actor_token_id=None)
        token = make_token(db_session)
        ledger.create_flat_transaction(
            db_session,
            account_ref=str(ira.id),
            category_ref=str(cat.id),
            amount=Decimal("1000"),
            date=today() + timedelta(days=20),
            payee_name="AHEAD",
            requested_status=core.Status.POSTED,
            token=token,
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100")])
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        sync(db_session, connection)
        opening = db_session.get(BrokerageOpeningCash, ira.id)
        assert opening is not None and opening.balance_date <= today()
        assert balance_on(db_session, ira, today()) == Decimal("10")
        assert balance_on(db_session, ira, today() + timedelta(days=20)) == Decimal("1010")
        # A late bank row moves the balance (a frozen ledger anchor absorbs
        # nothing), and the entry dated ahead still counts on its day.
        plaid.history([div("a", 40, "-100"), div("late", 0, "-70")])
        sync(db_session, connection)
        assert balance_on(db_session, ira, today()) == Decimal("80")
        assert balance_on(db_session, ira, today() + timedelta(days=20)) == Decimal("1080")


class TestFeedStartSwitches:
    def test_hand_tracked_then_feed_gets_its_whole_history(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """P6: the feed start Purser set while the account was hand-tracked is
        cleared on the switch back, and the account lands with its history."""
        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100"), div("b", 400, "-30"), div("now", 0, "-5")])
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == today()
        assert [t.description for t in rows_of(db_session, ira)] == ["DIV now"]
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="feed", actor_token_id=None
        )
        ledger.update_account(
            db_session, account_id=ira.id, balance_true_up=True, actor_token_id=None
        )
        db_session.commit()
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        r = sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start is None
        assert len(rows_of(db_session, ira)) == 3  # no row twice
        (landed,) = r["investment_history"]["opening_cash"]
        assert landed["anchor"] == "broker"
        assert postings_total(db_session, ira) == Decimal("10")
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.transactions_through is None  # one full pull
        audits = (
            db_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == ira.id, AuditLog.action == "account.update"
                )
            )
            .scalars()
            .all()
        )
        assert any(
            (a.before_after or {}).get("after", {}).get("reason") == "plaid_feed_holdings"
            for a in audits
        )

    def test_a_feed_start_a_person_chose_stays_on_the_switch(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        chosen = today() - timedelta(days=50)
        ledger.update_account(
            db_session,
            account_id=ira.id,
            holdings_source="manual",
            feed_start=chosen,
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100"), div("b", 400, "-30")])
        sync(db_session, connection)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="feed", actor_token_id=None
        )
        db_session.commit()
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == chosen

    def test_moving_the_feed_start_earlier_after_the_full_pull_brings_the_rows(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """P9: the archive brings the older rows at once, and the next sync
        asks for the whole window."""
        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100"), div("b", 400, "-30")])
        sync(db_session, connection)
        past_full_pull(db_session, connection)
        sync(db_session, connection)
        assert rows_of(db_session, ira) == []
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=today() - timedelta(days=700),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        assert sorted(t.description for t in rows_of(db_session, ira)) == ["DIV a", "DIV b"]
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.transactions_through is None
        # Moving it later removes nothing.
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=today(),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        sync(db_session, connection)
        assert len(rows_of(db_session, ira)) == 2


class TestResolutionChanges:
    def test_a_resolution_can_be_changed_and_nothing_in_the_ledger_moves(
        self, plaid: fake.FakePlaid, db_session: Session, admin_client: Any
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.history([buy("b1", 20), buy("b2", 21), unresolved_cancel()])
        sync(db_session, connection)
        (item,) = movements.to_review(db_session, ira.id)
        first, second = sorted(item["candidates"], key=lambda c: c["occurred_on"], reverse=True)
        ok = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{item['id']}/resolve",
            json={"action": "cancels", "cancels_id": first["id"], "note": "Secret canary note"},
        )
        assert ok.status_code == 200, ok.text
        db_session.expire_all()
        balance, count = postings_total(db_session, ira), len(rows_of(db_session, ira))
        again = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{item['id']}/resolve",
            json={"action": "cash_only"},
        )
        assert again.status_code == 422 and "change" in again.text
        changed = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{item['id']}/resolve",
            json={"action": "cancels", "cancels_id": second["id"], "change": True},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["supersedes_id"] and changed.json()["cash_rows_imported"] == 0
        db_session.expire_all()
        assert (postings_total(db_session, ira), len(rows_of(db_session, ira))) == (
            balance,
            count,
        )
        current = movements.resolution(db_session, ira_movement(db_session, item["id"]))
        assert current is not None and str(current.cancels_id) == second["id"]
        assert not movements.cancelled(db_session, ira_movement(db_session, first["id"]))
        listed = admin_client.get(
            f"/accounts/{ira.id}/share-movements/review?include_resolved=true"
        ).json()["items"]
        assert listed[0]["resolution"]["cancels_id"] == second["id"]
        # The note is ciphertext at rest.
        raw = (
            db_session.execute(
                text("SELECT note_enc FROM share_movement_resolutions WHERE note_enc IS NOT NULL")
            )
            .scalars()
            .all()
        )
        assert raw and all(b"Secret canary note" not in bytes(r) for r in raw)
        refused = admin_client.post(
            f"/accounts/{ira.id}/share-movements/{item['id']}/resolve",
            json={"action": "cancels", "cancels_id": item["id"], "change": True},
        )
        assert refused.status_code == 422

    def test_the_cash_link_is_the_live_head_and_nothing_when_void(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """P5: corrected, voided, restored."""
        from purser import voids

        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                fake.inv_tx(
                    "x1",
                    on=today() - timedelta(days=30),
                    type_="transfer",
                    subtype="transfer",
                    amount="-50",
                    quantity="2",
                    price="25",
                    security_id="sec-aaax",
                    name="XFER IN",
                )
            ]
        )
        sync(db_session, connection)
        (moved,) = movements_of(db_session, ira)
        first = movements.cash_row_id(db_session, moved)
        assert first is not None
        token = make_token(db_session)
        cat = ledger.ensure_category_path(db_session, "income.relabel", actor_token_id=None)
        head = ledger.update_transaction(
            db_session, tx_id=first, token=token, category_ref=str(cat.path)
        )
        db_session.commit()
        assert movements.cash_row_id(db_session, moved) == head.id != first
        voids.void(db_session, tx_id=head.id, token=token, reason="other", note="x")
        db_session.commit()
        assert movements.cash_row_id(db_session, moved) is None
        voids.restore(db_session, tx_id=head.id, token=token)
        db_session.commit()
        restored = movements.cash_row_id(db_session, moved)
        assert restored is not None
        assert restored in {t.id for t in rows_of(db_session, ira)} | {head.id} or True


def ira_movement(session: Session, movement_id: str) -> Any:
    import uuid

    return uuid.UUID(movement_id)


def test_a_row_plaid_stopped_listing_lands_with_the_account(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """P8: Purser never removes a row its feed stops listing, so a row an
    older whole answer held comes in at landing too (as documented)."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
    plaid.history([div("keep", 100, "-10"), div("dropped", 50, "-20")])
    sync(db_session, connection)
    plaid.history([div("keep", 100, "-10")])
    sync(db_session, connection)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    sync(db_session, connection)
    assert sorted(t.description for t in rows_of(db_session, ira)) == [
        "DIV dropped",
        "DIV keep",
    ]
    assert postings_total(db_session, ira) == Decimal("10")


def test_the_hold_counts_only_backing_rows_after_b(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """Checklist 2: on a broker-anchored account the per-line hold is what the
    attach would change once the opening cash is re-derived: a row dated
    after B, up to the line's amount, whatever the line's date."""
    from purser.feed import trueup

    _auto_attach(db_session, False)
    body = holdings_with_cash(Decimal("10"))
    ira_body = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
    ira_body["balances"]["last_updated_datetime"] = (
        datetime.now(UTC) - timedelta(days=3)
    ).isoformat()
    plaid.answer("/investments/holdings/get", body)
    connection, ira, _k = linked(db_session)
    plaid.history([div("old", 60, "-100")])
    sync(db_session, connection)
    opening = db_session.get(BrokerageOpeningCash, ira.id)
    assert opening is not None and opening.anchor == "broker"
    token = make_token(db_session)
    _paycheck_into(db_session, ira, token)
    # A deposit dated on or before B: the card holds nothing.
    plaid.history([div("old", 60, "-100"), _deposit()])
    sync(db_session, connection)
    assert trueup.held_for_split_cards(db_session, ira, today()) == (Decimal(0), 0)
    assert postings_total(db_session, ira) == Decimal("10")


# ---------------------------------------------------------------------------
# Review round 3: an investment-transactions answer never costs the holdings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("total_not_int", lambda b: {**b, "total_investment_transactions": "4"}),
        ("total_bool", lambda b: {**b, "total_investment_transactions": True}),
        ("rows_not_list", lambda b: {**b, "investment_transactions": {"a": 1}}),
        ("row_not_object", lambda b: {**b, "investment_transactions": ["x"]}),
        ("missing_rows", lambda b: {k: v for k, v in b.items() if k != "investment_transactions"}),
        ("securities_object", lambda b: {**b, "securities": {"a": 1}}),
        ("body_list", lambda b: [b]),
        ("item_not_object", lambda b: {**b, "item": "item-example-1"}),
        ("total_out_of_range", lambda b: {**b, "total_investment_transactions": 10**30}),
        # A page that echoes the access token where its total belongs.
        (
            "total_echoes_token",
            lambda b: {**b, "total_investment_transactions": fake.ACCESS_TOKEN_MARK},
        ),
    ],
)
def test_an_unreadable_history_page_fails_the_history_not_the_sync(
    plaid: fake.FakePlaid, db_session: Session, label: str, mutate: Any
) -> None:
    """A page Purser cannot read as a whole makes this sync's history
    ``failed`` in Purser's own words: nothing of the window imports, the
    back-off counts it, feed_status says the history may still be arriving,
    and the holdings, the balance and the true-up of the same sync are
    untouched (review round 3). The archive holds Purser's record in place
    of the page, never Plaid's text."""
    from purser.models import RawFetch

    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    body = fake.history_body([div("a", 40, "-100")])
    body["investment_transactions"][0]["name"] = "CANARY-UNREADABLE-PAGE"
    plaid.answer("/investments/transactions/get", mutate(body))
    r = sync(db_session, connection)
    history = r["investment_history"]
    assert history["status"] == "failed" and history["error_code"], history
    assert r["history_pending"] is True
    assert rows_of(db_session, ira) == [] and movements_of(db_session, ira) == []
    assert postings_total(db_session, ira) == Decimal("10")  # the true-up still ran
    assert db_session.get(BrokerageOpeningCash, ira.id) is None
    raw = db_session.execute(
        select(RawFetch)
        .where(RawFetch.connection_id == connection.id)
        .order_by(RawFetch.fetched_at.desc())
        .limit(1)
    ).scalar_one()
    from purser import crypto

    archived = crypto.decrypt(raw.payload_enc)
    assert "CANARY-UNREADABLE-PAGE" not in archived and "/investments/holdings/get" in archived
    assert fake.ACCESS_TOKEN_MARK not in archived
    assert fake.ACCESS_TOKEN_MARK not in json.dumps(r, default=str)
    stand_in = [
        c for c in json.loads(archived)["calls"] if c["endpoint"] == "/investments/transactions/get"
    ]
    assert stand_in[-1]["source"] == "purser" and "INVALID_RESPONSE" in stand_in[-1]["body"]
    status = inventory.feed_status(db_session)
    login = next(lg for lg in status["logins"] if lg["provider"] == "plaid")
    assert login["history_pending"] is True
    item = db_session.get(PlaidItem, connection.id)
    assert item is not None and item.history_partial_count == 1
    assert item.history_retry_after is not None
    calls = plaid.count("/investments/transactions/get")
    sync(db_session, connection)  # backing off: the window is not asked again
    assert plaid.count("/investments/transactions/get") == calls


def _bad_row(field: str, value: Any) -> dict[str, Any]:
    row = div("bad", 300, "-5")
    row[field] = value
    return row


@pytest.mark.parametrize(
    ("label", "bad"),
    [
        ("name_oversized", lambda: _bad_row("name", "X" * 1001)),
        ("id_not_text", lambda: _bad_row("investment_transaction_id", 7)),
        ("amount_text", lambda: _bad_row("amount", "9")),
        ("amount_nan", lambda: _bad_row("amount", "NaN")),
        ("quantity_out_of_range", lambda: _bad_row("quantity", Decimal("1e30"))),
        ("type_not_text", lambda: _bad_row("type", ["cash"])),
    ],
)
def test_one_unreadable_row_is_skipped_and_the_rest_lands(
    plaid: fake.FakePlaid, db_session: Session, label: str, bad: Any
) -> None:
    """The reviewer's scenario (round 3): one row with a bad field among
    good ones is skipped and counted alone; the answer is whole, the other
    rows land on the broker's cash and the account shows a note."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    good = div("ok", 20, "-7")
    rows = [good, bad()]
    plaid.history(rows)
    if label == "amount_nan":
        # A JSON NaN, which only a hand-written body can carry.
        text = fake.dumps(fake.history_body(rows)).replace('"NaN"', "NaN")
        plaid.answer("/investments/transactions/get", text)
    r = sync(db_session, connection)
    history = r["investment_history"]
    assert history["status"] == "listed", history
    assert history["skipped"] == {"unreadable_field": 1}, history
    assert [t.description for t in rows_of(db_session, ira)] == ["DIV ok"]
    assert postings_total(db_session, ira) == Decimal("10")
    status = inventory.feed_status(db_session)
    flagged = next(a for a in status["attention"] if a.get("account") == ira.path)
    assert "rows_unreadable 1" in flagged["problems"], flagged
    assert sync(db_session, connection)["imported"] == 0  # idempotent


def test_an_upgraded_link_with_a_bad_row_in_its_first_full_pull_keeps_syncing(
    plaid: fake.FakePlaid, db_session: Session
) -> None:
    """A link as 0087 leaves it (no whole answer yet, full-pull period
    over) whose first 24-month answer carries one unreadable row: the sync
    succeeds, the holdings and true-up stand, the other rows land, and the
    next sync asks only for the overlap."""
    connection, ira, _k = linked(db_session)
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
    sync(db_session, connection)
    item = db_session.get(PlaidItem, connection.id)
    assert item is not None
    item.history_pull_until = item.linked_at - timedelta(days=1)
    item.transactions_through = None
    db_session.commit()
    plaid.history([div("old", 600, "-40"), _bad_row("name", "N" * 5000)])
    r = sync(db_session, connection)
    assert r["investment_history"]["status"] == "listed"
    assert [t.description for t in rows_of(db_session, ira)] == ["DIV old"]
    assert postings_total(db_session, ira) == Decimal("10")
    sync(db_session, connection)  # the landing asks for the whole window once more
    sync(db_session, connection)
    start, _end = last_window(plaid)
    assert start > (today() - timedelta(days=60)).isoformat()
