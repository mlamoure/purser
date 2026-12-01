"""A later bank row backs a split's unbacked [Account] line (issue #627,
decision 180): attached at import when it is exactly and only that line's
other side, offered as a split_backing card otherwise, and detached exactly
and for good.

Synthetic data only: a fictional payroll, checking and 401(k) account. Feed
rows are dated relative to the pinned clock's today (the windows count from
it).
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.db
from purser.models import Suggestion
from tests.conftest import reset_db, today
from tests.test_feed import FeedHarness, _serve_accounts
from tests.test_splits_feed import (
    CHECKING,
    PAYROLL,
    RETIREMENT,
    SALARY,
    _balance,
    _connect,
    _count,
    _lines,
    _live,
    _row,
)

D = Decimal


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


def _cards(client: TestClient, status: str = "all") -> list[dict[str, Any]]:
    resp = client.get(
        "/suggestions",
        params={"kind": "split_backing", "status": status, "include_snoozed": True},
    )
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _split_unbacked(client: TestClient, pay_id: str, amount: str = "-600.00") -> str:
    """Split the paycheck with an unbacked [401k] line; the split row's id."""
    resp = client.put(f"/transactions/{pay_id}/split", json={"lines": _lines([], amount=amount)})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["transaction_id"])


def _auto(client: TestClient, on: bool = True) -> None:
    """The household setting split_backing_auto_attach (decision 180; off
    by default)."""
    resp = client.put("/config", json={"split_backing_auto_attach": on})
    assert resp.status_code == 200, resp.text
    assert resp.json()["values"]["split_backing_auto_attach"] is on


def _paycheck_split(
    harness: FeedHarness,
    checking: list[dict],
    retirement: list[dict] | None = None,
    *,
    auto: bool = True,
) -> tuple[str, str]:
    """Connect, sync the paycheck, split it with an unbacked 401(k) line:
    (connection id, split row id). ``auto`` turns automatic attach on (the
    tests of its conditions need it; the default install has it off)."""
    cid = _connect(harness, {"Demo Checking": checking, "Demo 401k": retirement or []})
    if auto:
        _auto(harness.client)
    harness.sync(cid)
    pay = next(r for r in _live(harness.client, CHECKING) if r["payee"] == PAYROLL)
    return cid, _split_unbacked(harness.client, pay["id"])


def _retirement_rows(client: TestClient) -> list[dict[str, Any]]:
    """The 401(k)'s own bank rows (not the split's line leg)."""
    return [r for r in _live(client, RETIREMENT) if not r["split_account_path"]]


def _corrections_of(engine: Engine, tx_id: str) -> int:
    return _count(engine, "SELECT COUNT(*) FROM transactions WHERE reverses_id = :id", id=tx_id)


def _account_line(client: TestClient, split_id: str) -> dict[str, Any]:
    detail = client.get(f"/transactions/{split_id}").json()
    return dict(next(line for line in detail["split"]["lines"] if line["kind"] == "account"))


def _pay() -> list[dict[str, Any]]:
    return [_row("pay", 5, "2500.00", PAYROLL)]


class TestAttachAtImport:
    def test_the_contribution_that_arrives_days_later_is_attached_once(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        assert _account_line(client, split_id)["unbacked"] is True
        assert _balance(client, RETIREMENT) == D("600.00")  # the line's own leg
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        stats = harness.sync(cid)
        assert stats["split_backing_attached"] == 1
        # Counted once, the split kept its id and gained no correction pair.
        assert _balance(client, RETIREMENT) == D("600.00")
        assert _corrections_of(migrated_engine, split_id) == 0
        line = _account_line(client, split_id)
        assert line["unbacked"] is False and len(line["backing_ids"]) == 1
        assert line["backed_automatically"]["suggestion_id"]
        (card,) = _cards(client)
        assert (card["status"], card["source"]) == ("accepted", "automatic")
        assert card["draft"]["automatic"] is True
        assert card["result_entity_id"] == split_id
        assert card["headline"].startswith("Attached the 600.00 row")
        assert (
            _count(
                migrated_engine,
                "SELECT COUNT(*) FROM audit_log WHERE action = 'transaction.split_attach'",
            )
            == 1
        )
        # Done for you lists it, with the card for Undo; it never counts.
        (done,) = client.get("/suggestions/attached-automatically").json()
        assert done["suggestion_id"] == card["id"] and D(done["posted_amount"]) == D("600.00")
        summary = client.get("/attention/summary").json()
        confirmed = next(t for t in summary["types"] if t["key"] == "confirmed_automatically")
        assert (confirmed["count"], confirmed["counted"]) == (1, 0)
        with purser.db.get_sessionmaker()() as session:
            from purser import attention, digest

            backed = digest.whats_new(session)["splits_backed"]
            picture = attention.picture(session, kind="confirmed_automatically")
        assert backed["count"] == 1 and backed["lines"][0]["transaction_id"] == split_id
        (group,) = picture["groups"]
        assert group["items"][0]["kind"] == "split_backing"
        assert group["items"][0]["actions"] == []

        # The same fetch again: nothing new, nothing attached twice.
        again = harness.sync(cid)
        assert (again["imported"], again["split_backing_attached"]) == (0, 0)
        assert _balance(client, RETIREMENT) == D("600.00")

    def test_undo_detaches_exactly_and_is_never_attached_again(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        accounts = {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        _serve_accounts(harness, accounts)
        harness.sync(cid)
        (card,) = _cards(client)
        (backer_id,) = _account_line(client, split_id)["backing_ids"]
        with migrated_engine.connect() as conn:
            original = conn.execute(
                text("SELECT content_hash FROM transactions WHERE id = :id"), {"id": backer_id}
            ).scalar()
        resp = client.post(f"/suggestions/{card['id']}/undo")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "rejected"
        (clone,) = _retirement_rows(client)
        assert clone["status"] == "posted" and clone["id"] != backer_id
        with migrated_engine.connect() as conn:
            moved = conn.execute(
                text("SELECT content_hash FROM transactions WHERE id = :id"), {"id": clone["id"]}
            ).scalar()
        assert moved == original  # the hash moved onto the clone: re-import adds nothing
        assert _account_line(client, split_id)["unbacked"] is True
        assert _corrections_of(migrated_engine, split_id) == 0
        assert client.get("/suggestions/attached-automatically").json() == []
        # Remembered: the next syncs neither re-import nor re-attach it.
        for _ in range(2):
            stats = harness.sync(cid)
            assert (stats["imported"], stats["split_backing_attached"]) == (0, 0)
        assert [c["status"] for c in _cards(client)] == ["rejected"]
        assert _balance(client, RETIREMENT) == D("1200.00")  # what the person chose

    def test_unsplit_after_an_attach_restores_the_row(self, harness: FeedHarness) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        harness.sync(cid)
        body = client.delete(f"/transactions/{split_id}/split").json()
        (restored,) = body["restored_ids"]
        assert client.get(f"/transactions/{restored}").json()["status"] == "posted"
        assert _balance(client, RETIREMENT) == D("600.00")
        assert _balance(client, CHECKING) == D("2500.00")
        assert client.get("/suggestions/attached-automatically").json() == []

    def test_a_pending_row_gets_a_card_and_its_posted_successor_takes_its_place(
        self, harness: FeedHarness
    ) -> None:
        """A pending row is never attached on its own (if it posted for
        another amount, the merged pending would stay the backer): it gets a
        card. Accepted, its posted successor takes its place in the split."""
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        _serve_accounts(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB", pending=True)]},
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        (card,) = _cards(client, "open")
        assert card["draft"]["rows"][0]["status"] == "pending"
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        # The bank posts it under a new identity (another text and date).
        _serve_accounts(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("c2", 1, "600.00", "CONTRIB POSTED")]},
        )
        stats = harness.sync(cid)
        assert stats["split_backing_attached"] == 0
        assert _balance(client, RETIREMENT) == D("600.00")  # counted once
        (backer,) = _account_line(client, split_id)["backing_ids"]
        assert client.get(f"/transactions/{backer}").json()["description"] == "CONTRIB POSTED"

    def test_only_recent_user_splits_and_rows_near_the_split_are_considered(
        self, harness: FeedHarness
    ) -> None:
        """A split older than 30 days and a row more than 7 days from the
        split are never considered: no attach and no card."""
        pays = [_row("old", 35, "2500.00", PAYROLL), _row("new", 20, "2500.00", PAYROLL)]
        retirement = [
            # 33 days ago: within 7 days of the old split only, which is past
            # the 30-day window; 9 days ago: 11 days from the new one.
            _row("c-old", 33, "600.00", "CONTRIB"),
            _row("c-far", 9, "600.00", "CONTRIB"),
        ]
        cid = _connect(harness, {"Demo Checking": pays, "Demo 401k": retirement})
        _auto(harness.client)
        harness.sync(cid)
        client = harness.client
        split_ids = [
            _split_unbacked(client, r["id"])
            for r in _live(client, CHECKING)
            if r["payee"] == PAYROLL
        ]
        assert len(split_ids) == 2
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _cards(client) == []
        for split_id in split_ids:
            assert _account_line(client, split_id)["unbacked"] is True

    def test_a_split_no_person_or_agent_made_is_never_considered(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """Only a person's or an agent's split line is a declaration: a split
        an import wrote (a QIF file's) is history, left alone."""
        cid, split_id = _paycheck_split(harness, pay := _pay())
        with migrated_engine.begin() as conn:
            # What a QIF import's split looks like: the same rows, written by
            # an import (the posted guard is bypassed for the fixture only).
            conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                text("UPDATE transactions SET origin = 'import' WHERE id = :id"), {"id": split_id}
            )
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _cards(harness.client) == []
        assert _account_line(harness.client, split_id)["unbacked"] is True


class TestTheSetting:
    def test_off_by_default_every_case_is_a_card_and_accepting_attaches(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """With split_backing_auto_attach off (the default), even the exact,
        unique, posted row is a card; accepting it is one click."""
        cid, split_id = _paycheck_split(harness, pay := _pay(), auto=False)
        client = harness.client
        assert client.get("/config").json()["values"]["split_backing_auto_attach"] is False
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _account_line(client, split_id)["unbacked"] is True
        (card,) = _cards(client, "open")
        assert card["source"] == "detected"
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert _balance(client, RETIREMENT) == D("600.00")
        assert _corrections_of(migrated_engine, split_id) == 0
        assert client.get("/suggestions/attached-automatically").json() == []

    def test_the_daily_job_attaches_a_row_split_after_it_arrived_only_when_on(
        self, harness: FeedHarness
    ) -> None:
        from purser import matching

        cid = _connect(
            harness, {"Demo Checking": _pay(), "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        harness.sync(cid)
        client = harness.client
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"])
        matching.run_matching_job()
        assert _account_line(client, split_id)["unbacked"] is True  # off: a card
        assert len(_cards(client, "open")) == 1
        _auto(client)
        matching.run_matching_job()
        assert _account_line(client, split_id)["unbacked"] is False
        assert _balance(client, RETIREMENT) == D("600.00")


class TestReviewCases:
    """The independent review's probes of #804, as tests."""

    def test_a_nearer_paycheck_from_the_same_payer_stops_the_attach(
        self, harness: FeedHarness
    ) -> None:
        """Weekly pay: last week's split line still waits; this week's
        contribution arrives with this week's paycheck, not split yet. The
        row is probably that paycheck's, so it is a card, never attached to
        last week's split."""
        pays = [_row("pay1", 8, "2500.00", PAYROLL)]
        cid = _connect(harness, {"Demo Checking": pays, "Demo 401k": []})
        _auto(harness.client)
        harness.sync(cid)
        client = harness.client
        first = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        last_week = _split_unbacked(client, first["id"])
        pays2 = [*pays, _row("pay2", 1, "2500.00", PAYROLL)]
        _serve_accounts(
            harness, {"Demo Checking": pays2, "Demo 401k": [_row("c2", 1, "600.00", "CONTRIB")]}
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _account_line(client, last_week)["unbacked"] is True
        assert len(_cards(client, "open")) == 1

    def test_a_transfer_whose_other_side_arrives_later_is_detached_and_asked(
        self, harness: FeedHarness
    ) -> None:
        """Sync 1 brings only the 401(k) side of a transfer, which fits the
        line and is attached. Sync 2 brings the checking side: the planner
        would now pair it, so the attach is taken back exactly and the
        person is asked (the real contribution arrives too)."""
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        xfer_in = _row("xin", 3, "600.00", "ACH CREDIT 4471")
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [xfer_in]})
        assert harness.sync(cid)["split_backing_attached"] == 1
        checking = [*pay, _row("xout", 3, "-600.00", "ACH DEBIT 4471")]
        contrib = _row("c", 1, "600.00", "CONTRIB")
        _serve_accounts(harness, {"Demo Checking": checking, "Demo 401k": [xfer_in, contrib]})
        stats = harness.sync(cid)
        assert stats["split_backing_attached"] == 0
        assert _account_line(client, split_id)["unbacked"] is True
        assert client.get("/suggestions/attached-automatically").json() == []
        cards = _cards(client, "open")
        assert {c["draft"]["rows"][0]["amount"] for c in cards} == {"600.0000"}
        assert len(cards) == 2  # the transfer's row (re-opened) and the contribution
        assert not [c for c in _cards(client) if c["status"] == "rejected"]  # not remembered
        pairs = client.get("/suggestions", params={"kind": "transfer_pair"}).json()
        assert len(pairs) == 1
        with purser.db.get_sessionmaker()() as session:
            from purser import digest

            unattached = digest.whats_new(session)["splits_unattached"]
        assert unattached["count"] == 1 and unattached["lines"][0]["transaction_id"] == split_id
        assert _balance(client, RETIREMENT) == D("1800.00")  # line + two rows, nothing hidden

    def test_a_backing_made_while_the_step_ran_wins(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The step reads the lines; a person backs the line with two fund
        rows in another session and commits (a backing-only re-split keeps
        the split's id); the step reads the line again under its locks and
        leaves it. Without that, the 600 line was backed by 1200."""
        from purser import split_backing

        rows = [
            _row("c", 2, "600.00", "CONTRIB"),
            _row("fa", 2, "300.00", "FUND A"),
            _row("fb", 2, "300.00", "FUND B"),
        ]
        cid = _connect(harness, {"Demo Checking": _pay(), "Demo 401k": rows})
        _auto(harness.client)
        harness.sync(cid)
        client = harness.client
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"])
        funds = [r["id"] for r in _retirement_rows(client) if r["payee"] in ("FUND A", "FUND B")]
        real = split_backing._transfer_claims

        def racing(session: Any) -> set[uuid.UUID]:
            resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines(funds)})
            assert resp.status_code == 200, resp.text
            assert resp.json()["transaction_id"] == split_id
            return real(session)

        monkeypatch.setattr(split_backing, "_transfer_claims", racing)
        with purser.db.get_sessionmaker()() as session:
            attached = split_backing.attach_arrivals(session)
            session.commit()
        monkeypatch.setattr(split_backing, "_transfer_claims", real)
        assert attached == 0
        assert sorted(_account_line(client, split_id)["backing_ids"]) == sorted(funds)
        assert _balance(client, RETIREMENT) == D("1200.00")  # the line's 600 + the 600 row

    def test_a_card_accepted_while_the_line_was_backed_meanwhile_is_withdrawn(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A card is resolved, then the line is backed in another session
        while the accept waits on the split row: the accept resolves again
        under the lock and is refused."""
        from purser import ledger as ledger_service
        from purser import split_backing

        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "CONTRIB B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": rows})
        harness.sync(cid)
        first, _second = _cards(client, "open")
        other = next(
            r["id"] for r in _retirement_rows(client) if r["id"] != first["draft"]["rows"][0]["id"]
        )
        real = ledger_service.lock_rows
        fired: list[bool] = []

        def racing(session: Any, txs: Any) -> None:
            if not fired:
                fired.append(True)
                resp = client.put(
                    f"/transactions/{split_id}/split", json={"lines": _lines([other])}
                )
                assert resp.status_code == 200, resp.text
            real(session, txs)

        monkeypatch.setattr(split_backing.ledger_service, "lock_rows", racing)
        with purser.db.get_sessionmaker()() as session:
            from purser import suggestions as suggestions_service
            from purser.models import ApiToken, User

            user = User(email="race@example.com")
            session.add(user)
            session.flush()
            token = ApiToken(user_id=user.id, name="race", token_hash="x", scopes=["write"])
            session.add(token)
            session.flush()
            with pytest.raises(suggestions_service.SuggestionWithdrawn):
                suggestions_service.decide(
                    session, suggestion_id=uuid.UUID(first["id"]), decision="accept", token=token
                )
            session.rollback()
        monkeypatch.setattr(split_backing.ledger_service, "lock_rows", real)
        assert _account_line(client, split_id)["backing_ids"] == [other]
        assert _balance(client, RETIREMENT) == D("1200.00")

    def test_an_explicit_resplit_reads_the_backing_under_its_lock(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A re-split naming the two fund rows reads the split's backing only
        after it locks the split row: an attach committed by another session
        just before is seen and replaced, not kept beside the fund rows."""
        from purser import ledger as ledger_service
        from purser import splits

        rows = [
            _row("c", 2, "600.00", "CONTRIB"),
            _row("fa", 2, "300.00", "FUND A"),
            _row("fb", 2, "300.00", "FUND B"),
        ]
        cid = _connect(harness, {"Demo Checking": _pay(), "Demo 401k": rows})
        harness.sync(cid)
        client = harness.client
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"])
        by_payee = {r["payee"]: r["id"] for r in _retirement_rows(client)}
        funds = [by_payee["FUND A"], by_payee["FUND B"]]
        real = ledger_service.lock_rows
        fired: list[bool] = []

        def racing(session: Any, txs: Any) -> None:
            if not fired:
                fired.append(True)
                # Another session attaches the 600 row and commits first.
                with purser.db.get_sessionmaker()() as other:
                    from purser.models import ApiToken, User

                    user = User(email="other@example.com")
                    other.add(user)
                    other.flush()
                    tok = ApiToken(user_id=user.id, name="o", token_hash="y", scopes=["write"])
                    other.add(tok)
                    other.flush()
                    splits.split_transaction(
                        other,
                        tx_id=uuid.UUID(split_id),
                        lines=[
                            splits.LineInput(target="income.salary", amount=D("4000.00")),
                            splits.LineInput(target="expenses.taxes", amount=D("-900.00")),
                            splits.LineInput(
                                target=f"[{RETIREMENT}]",
                                amount=D("-600.00"),
                                backing_ids=(uuid.UUID(by_payee["CONTRIB"]),),
                            ),
                        ],
                        token=tok,
                    )
                    other.commit()
            real(session, txs)

        monkeypatch.setattr(splits.ledger_service, "lock_rows", racing)
        resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines(funds)})
        monkeypatch.setattr(splits.ledger_service, "lock_rows", real)
        assert resp.status_code == 200, resp.text
        assert resp.json()["backing_restored"] == [by_payee["CONTRIB"]]
        assert sorted(_account_line(client, split_id)["backing_ids"]) == sorted(funds)
        assert _balance(client, RETIREMENT) == D("1200.00")

    def test_a_detach_survives_a_purge_and_replay(self, harness: FeedHarness) -> None:
        """The memory is keyed on the bank identity, which the replay brings
        back, not on the row the purge deletes."""
        from purser.admin import feed_repair

        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        accounts = {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        _serve_accounts(harness, accounts)
        harness.sync(cid)
        (card,) = _cards(client)
        assert client.post(f"/suggestions/{card['id']}/undo").status_code == 200
        with purser.db.get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, RETIREMENT)
            feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            session.commit()
        with purser.db.get_sessionmaker()() as session:
            _conn, fetch_ids = feed_repair.replay_plan(session, cid, None)
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
            session.commit()
        assert totals.get("split_backing_attached", 0) == 0
        assert _account_line(client, split_id)["unbacked"] is True
        assert not [
            c for c in _cards(client) if (c["status"], c["source"]) == ("accepted", "automatic")
        ]
        assert harness.sync(cid)["split_backing_attached"] == 0

    def test_a_detach_survives_a_resplit_an_unsplit_and_a_new_split(
        self, harness: FeedHarness
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        accounts = {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        _serve_accounts(harness, accounts)
        harness.sync(cid)
        (card,) = _cards(client)
        assert client.post(f"/suggestions/{card['id']}/undo").status_code == 200
        resp = client.put(
            f"/transactions/{split_id}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "4100.00"},
                    {"category": "expenses.taxes", "amount": "-1000.00"},
                    {"category": f"[{RETIREMENT}]", "amount": "-600.00", "backing_ids": []},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        new_id = resp.json()["transaction_id"]
        assert new_id != split_id
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert client.delete(f"/transactions/{new_id}/split").status_code == 200
        flat = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        _split_unbacked(client, flat["id"])
        # Every split of the paycheck is one correction chain, so the
        # rejection still names this line: nothing is attached again.
        assert harness.sync(cid)["split_backing_attached"] == 0

    def test_the_candidates_list_leaves_out_a_zero_row(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """A zero row (what a voided row will be, #803) backs nothing and is
        not listed in the split editor's candidates."""
        _cid, split_id = _paycheck_split(harness, _pay(), auto=False)
        with migrated_engine.begin() as conn:
            conn.execute(text("SET LOCAL session_replication_role = replica"))
            row = conn.execute(
                text(
                    "INSERT INTO transactions (date, status, origin) VALUES "
                    "(:d, 'posted', 'import') RETURNING id"
                ),
                {"d": today() - timedelta(days=2)},
            ).scalar_one()
            for path in (RETIREMENT, "expenses.uncategorized"):
                conn.execute(
                    text(
                        "INSERT INTO postings (transaction_id, account_id, amount, currency) "
                        "SELECT :t, id, 0, 'USD' FROM accounts WHERE path = :p"
                    ),
                    {"t": row, "p": path},
                )
        found = harness.client.get(
            f"/transactions/{split_id}/split/candidates",
            params={"account": RETIREMENT, "amount": "600.00"},
        ).json()["candidates"]
        assert str(row) not in [c["id"] for c in found]


def _write_token(session: Any) -> Any:
    from purser.models import ApiToken, User

    user = User(email=f"race_{uuid.uuid4().hex[:6]}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id, name="race", token_hash=uuid.uuid4().hex, scopes=["read", "write"]
    )
    session.add(token)
    session.flush()
    return token


def _attached_then_counterpart(
    harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str, dict[str, Any]]:
    """An automatic attach of a 401(k) row whose transfer counterpart then
    lands in a sync whose re-check is held back: (connection, split, card)."""
    from purser import split_backing

    cid, split_id = _paycheck_split(harness, pay := _pay())
    client = harness.client
    xin = _row("xin", 3, "600.00", "ACH CREDIT 4471")
    _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [xin]})
    assert harness.sync(cid)["split_backing_attached"] == 1
    (card,) = _cards(client)
    real = split_backing.recheck_automatic
    monkeypatch.setattr(split_backing, "recheck_automatic", lambda session: 0)
    checking = [*pay, _row("xout", 3, "-600.00", "ACH DEBIT 4471")]
    _serve_accounts(harness, {"Demo Checking": checking, "Demo 401k": [xin]})
    harness.sync(cid)
    monkeypatch.setattr(split_backing, "recheck_automatic", real)
    assert _account_line(client, split_id)["unbacked"] is False
    return cid, split_id, card


class TestStaleReads:
    """Every backing writer locks the split row first and reads the backing
    again under that lock (the re-review of #804)."""

    def test_an_unsplit_never_loses_a_row_attached_while_it_read(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Un-split reads the split's backing; a sync attaches a contribution
        in another session meanwhile. Un-split holds the split row before it
        reads, so the attach waits (the step skips a held row) and the
        contribution stays a live row of its own."""
        from purser import split_backing, splits

        cid = _connect(
            harness,
            {
                "Demo Checking": [_row("pay", 5, "2500.00", PAYROLL)],
                "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")],
            },
        )
        _auto(harness.client)
        harness.sync(cid)
        client = harness.client
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"])
        real = splits.current_backers
        fired: list[int] = []

        def racing(session: Any, tx: Any) -> Any:
            out = real(session, tx)
            if not fired:
                fired.append(1)
                with purser.db.get_sessionmaker()() as other:
                    fired.append(split_backing.attach_arrivals(other))
                    other.commit()
            return out

        monkeypatch.setattr(splits, "current_backers", racing)
        resp = client.delete(f"/transactions/{split_id}/split")
        monkeypatch.setattr(splits, "current_backers", real)
        assert resp.status_code == 200, resp.text
        assert fired[1] == 0  # the split row was held: nothing attached
        assert _balance(client, RETIREMENT) == D("600.00")
        assert [r["payee"] for r in _live(client, RETIREMENT)] == ["CONTRIB"]

    def test_an_unsplit_never_restores_a_row_the_recheck_detached(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser import split_backing, splits

        _cid, split_id, _card = _attached_then_counterpart(harness, monkeypatch)
        client = harness.client
        real = splits.current_backers
        fired: list[int] = []

        def racing(session: Any, tx: Any) -> Any:
            out = real(session, tx)
            if not fired:
                fired.append(1)
                with purser.db.get_sessionmaker()() as other:
                    fired.append(split_backing.recheck_automatic(other))
                    other.commit()
            return out

        monkeypatch.setattr(splits, "current_backers", racing)
        resp = client.delete(f"/transactions/{split_id}/split")
        monkeypatch.setattr(splits, "current_backers", real)
        assert resp.status_code == 200, resp.text
        assert fired[1] == 0  # the re-check skipped the held split
        rows = [r for r in _retirement_rows(client) if r["payee"] == "ACH CREDIT 4471"]
        assert len(rows) == 1

    def test_an_undo_after_the_recheck_detached_the_row_detaches_nothing(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The re-check detaches and commits while a person's Undo, having
        read the card, waits on the split row: the Undo reads again under the
        lock and is refused; the row is restored once."""
        from purser import split_backing
        from purser import suggestions as suggestions_service

        _cid, _split_id, card = _attached_then_counterpart(harness, monkeypatch)
        client = harness.client
        real_attached = split_backing._attached_rows
        real_recheck = split_backing.recheck_automatic
        fired: list[int] = []

        def stale(session: Any, c: Any) -> Any:
            found = real_attached(session, c)
            if not fired:
                fired.append(1)
                with purser.db.get_sessionmaker()() as other:
                    fired.append(real_recheck(other))
                    other.commit()
            return found

        monkeypatch.setattr(split_backing, "_attached_rows", stale)
        with purser.db.get_sessionmaker()() as session:
            token = _write_token(session)
            with pytest.raises(suggestions_service.SuggestionError):
                suggestions_service.undo_match_decision(
                    session, suggestion_id=uuid.UUID(card["id"]), token=token
                )
            session.rollback()
        monkeypatch.setattr(split_backing, "_attached_rows", real_attached)
        assert fired[1] == 1  # the re-check took it back
        rows = [r for r in _retirement_rows(client) if r["payee"] == "ACH CREDIT 4471"]
        assert len(rows) == 1
        assert _balance(client, RETIREMENT) == D("1200.00")  # the line's leg and one row

    def test_the_recheck_detaches_nothing_an_undo_committed_while_it_scanned(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An Undo commits between the re-check's transfer scan and its
        locks: the re-check reads again under the locks and leaves it."""
        from purser import split_backing

        _cid, _split_id, card = _attached_then_counterpart(harness, monkeypatch)
        client = harness.client
        real = split_backing._would_pair
        fired: list[int] = []

        def undo_first(session: Any, row: Any) -> bool:
            if not fired:
                fired.append(1)
                resp = client.post(f"/suggestions/{card['id']}/undo")
                assert resp.status_code == 200, resp.text
            return real(session, row)

        monkeypatch.setattr(split_backing, "_would_pair", undo_first)
        with purser.db.get_sessionmaker()() as session:
            assert split_backing.recheck_automatic(session) == 0
            session.commit()
        monkeypatch.setattr(split_backing, "_would_pair", real)
        rows = [r for r in _retirement_rows(client) if r["payee"] == "ACH CREDIT 4471"]
        assert len(rows) == 1
        assert _balance(client, RETIREMENT) == D("1200.00")

    def test_detach_refuses_a_row_that_no_longer_backs_the_split(
        self, harness: FeedHarness
    ) -> None:
        from purser import splits
        from purser.models import Transaction

        cid, split_id = _paycheck_split(harness, pay := _pay())
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        harness.sync(cid)
        (backer,) = _account_line(harness.client, split_id)["backing_ids"]
        with purser.db.get_sessionmaker()() as session:
            head = session.get(Transaction, uuid.UUID(split_id))
            row = session.get(Transaction, uuid.UUID(backer))
            splits.detach_rows(session, head=head, rows=[row], token=None, reason="test")
            with pytest.raises(splits.SplitError, match="no longer backs"):
                splits.detach_rows(session, head=head, rows=[row], token=None, reason="test")
            session.rollback()


class TestMemoryAndConsistency:
    def test_a_rejected_pending_stays_rejected_when_it_posts(self, harness: FeedHarness) -> None:
        """The person rejects the card for a pending contribution; the bank
        posts it under a new identity: the rejection holds for the posted
        row (its bank line's earlier identity), automatically and as a card."""
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        _serve_accounts(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB", pending=True)]},
        )
        harness.sync(cid)
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        _serve_accounts(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("c2", 1, "600.00", "CONTRIB POSTED")]},
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _cards(client, "open") == []
        assert _account_line(client, split_id)["unbacked"] is True

    def test_a_taken_back_row_is_never_attached_again_on_its_own(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """After the re-check takes an attach back, later syncs never attach
        that row again by themselves, even once the transfer reading is gone
        (the pair rejected as not a transfer): the card asks the person."""
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        xin = _row("xin", 3, "600.00", "ACH CREDIT 4471")
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [xin]})
        assert harness.sync(cid)["split_backing_attached"] == 1
        checking = [*pay, _row("xout", 3, "-600.00", "ACH DEBIT 4471")]
        _serve_accounts(harness, {"Demo Checking": checking, "Demo 401k": [xin]})
        assert harness.sync(cid)["split_backing_attached"] == 0  # taken back
        (pair,) = client.get("/suggestions", params={"kind": "transfer_pair"}).json()
        resp = client.post(f"/suggestions/{pair['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        for _ in range(2):
            assert harness.sync(cid)["split_backing_attached"] == 0
        (card,) = _cards(client, "open")
        assert card["draft"]["taken_back"] is True
        assert _account_line(client, split_id)["unbacked"] is True

    def test_an_income_credit_is_never_flipped_back_and_forth(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """The re-check reads pairs exactly as the candidate list does
        (income credits left out), so a row described like a reward is
        detached at most once over several syncs."""
        cid, _split_id = _paycheck_split(harness, pay := _pay())
        checking = [*pay, _row("xout", 3, "-600.00", "ONLINE DEBIT 4471")]
        accounts = {
            "Demo Checking": checking,
            "Demo 401k": [_row("r", 3, "600.00", "CASH REWARDS")],
        }
        _serve_accounts(harness, accounts)
        attached = [harness.sync(cid)["split_backing_attached"] for _ in range(4)]
        detaches = _count(
            migrated_engine,
            "SELECT COUNT(*) FROM audit_log WHERE action = 'transaction.split_detach'",
        )
        assert detaches <= 1
        assert sum(attached) <= 1


class TestVoids:
    """#637's voids: a voided row is no candidate and no nearer paycheck; a
    row that backs a line cannot be voided; a restored void keeps the
    detach memory."""

    def _void(self, client: TestClient, tx_id: str) -> Any:
        return client.post(f"/transactions/{tx_id}/void", json={"reason": "other", "note": "test"})

    def test_a_voided_row_is_never_offered_or_attached(self, harness: FeedHarness) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay(), auto=False)
        client = harness.client
        accounts = {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        _serve_accounts(harness, accounts)
        harness.sync(cid)
        (_card,) = _cards(client, "open")
        (row,) = _retirement_rows(client)
        assert self._void(client, row["id"]).status_code == 200
        _auto(client)
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _cards(client, "open") == []  # the card was withdrawn
        assert _account_line(client, split_id)["unbacked"] is True
        found = client.get(
            f"/transactions/{split_id}/split/candidates",
            params={"account": RETIREMENT, "amount": "600.00"},
        ).json()["candidates"]
        assert row["id"] not in [c["id"] for c in found]

    def test_a_voided_paycheck_is_no_nearer_paycheck(self, harness: FeedHarness) -> None:
        pays = [_row("pay1", 8, "2500.00", PAYROLL)]
        cid = _connect(harness, {"Demo Checking": pays, "Demo 401k": []})
        _auto(harness.client)
        harness.sync(cid)
        client = harness.client
        first = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        last_week = _split_unbacked(client, first["id"])
        pays2 = [*pays, _row("pay2", 1, "2500.00", PAYROLL)]
        _serve_accounts(harness, {"Demo Checking": pays2, "Demo 401k": []})
        harness.sync(cid)
        duplicate = next(
            r for r in _live(client, CHECKING) if r["payee"] == PAYROLL and not r["split_lines"]
        )
        assert self._void(client, duplicate["id"]).status_code == 200
        _serve_accounts(
            harness, {"Demo Checking": pays2, "Demo 401k": [_row("c2", 2, "600.00", "CONTRIB")]}
        )
        assert harness.sync(cid)["split_backing_attached"] == 1
        assert _account_line(client, last_week)["unbacked"] is False

    def test_a_row_that_backs_a_line_cannot_be_voided(self, harness: FeedHarness) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        harness.sync(cid)
        (backer,) = _account_line(client, split_id)["backing_ids"]
        resp = self._void(client, backer)
        assert resp.status_code == 422, resp.text
        assert _account_line(client, split_id)["backing_ids"] == [backer]

    def test_a_restored_void_keeps_the_detach_memory(self, harness: FeedHarness) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]}
        )
        harness.sync(cid)
        (card,) = _cards(client)
        assert client.post(f"/suggestions/{card['id']}/undo").status_code == 200
        (row,) = _retirement_rows(client)
        assert self._void(client, row["id"]).status_code == 200
        resp = client.post(f"/transactions/{row['id']}/restore")
        assert resp.status_code == 200, resp.text
        assert harness.sync(cid)["split_backing_attached"] == 0
        assert _account_line(client, split_id)["unbacked"] is True
        assert len(_retirement_rows(client)) == 1


class TestSignChangeGuard:
    """#801's guard walks a merged row to its split head: a sign-flipped copy
    of a row attached to a split line is skipped like a posted original's,
    naming the split; after a detach it names the row back as it was."""

    def _sign_card(self, client: TestClient) -> dict[str, Any]:
        (card,) = client.get("/suggestions", params={"kind": "sign_change", "status": "all"}).json()
        return dict(card)

    def test_a_flipped_copy_of_an_automatically_attached_row_is_skipped(
        self, harness: FeedHarness
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        contrib = _row("c", 2, "600.00", "CONTRIB")
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [contrib]})
        assert harness.sync(cid)["split_backing_attached"] == 1
        flipped = {**contrib, "id": "c-flip", "amount": "-600.00"}
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [flipped]})
        stats = harness.sync(cid)
        assert (stats["imported"], stats["sign_changed"], stats["skipped_sign_changed"]) == (
            0,
            1,
            1,
        )
        assert self._sign_card(client)["draft"]["pairs"][0]["original_id"] == split_id
        assert _balance(client, RETIREMENT) == D("600.00")
        assert _account_line(client, split_id)["unbacked"] is False

    def test_a_flipped_copy_of_a_detached_row_names_the_row_back_as_it_was(
        self, harness: FeedHarness
    ) -> None:
        cid, _split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        contrib = _row("c", 2, "600.00", "CONTRIB")
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [contrib]})
        harness.sync(cid)
        (card,) = _cards(client)
        assert client.post(f"/suggestions/{card['id']}/undo").status_code == 200
        (clone,) = _retirement_rows(client)
        flipped = {**contrib, "id": "c-flip", "amount": "-600.00"}
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [flipped]})
        stats = harness.sync(cid)
        assert (stats["imported"], stats["sign_changed"], stats["skipped_sign_changed"]) == (
            0,
            1,
            1,
        )
        assert self._sign_card(client)["draft"]["pairs"][0]["original_id"] == clone["id"]
        assert _balance(client, RETIREMENT) == D("1200.00")  # the line's leg and the row


# One fund worth 100.00 on the feed-holdings brokerage of the true-up tests.
HELD = ({"id": "h-1", "symbol": "EXFND", "shares": "1", "market_value": "100.00"},)


def _trueup_statuses() -> list[str]:
    """The balance true-up's status per account on the last sync's audit row
    (where every skip reason is recorded)."""
    from sqlalchemy import select

    from purser.models import AuditLog

    with purser.db.get_sessionmaker()() as session:
        row = session.execute(
            select(AuditLog)
            .where(AuditLog.action == "connection.sync")
            .order_by(AuditLog.at.desc())
            .limit(1)
        ).scalar_one()
        return [t["status"] for t in (row.before_after["after"].get("balance_true_up") or [])]


def _trueup_blocks() -> list[dict[str, Any]]:
    """The last sync's whole true-up block per account."""
    from sqlalchemy import select

    from purser.models import AuditLog

    with purser.db.get_sessionmaker()() as session:
        row = session.execute(
            select(AuditLog)
            .where(AuditLog.action == "connection.sync")
            .order_by(AuditLog.at.desc())
            .limit(1)
        ).scalar_one()
        return list(row.before_after["after"].get("balance_true_up") or [])


class TestTrueUp:
    """A feed-holdings brokerage (one fund worth 100.00) receives a 600.00
    contribution for a split's line: the broker's balance goes from 100.00 to
    700.00. Counted twice, the cash would read 1200.00 against the broker's
    600.00 and the true-up would post -600.00 now and +600.00 once the split
    is fixed (decision 119's true-up, decision 180)."""

    def _setup(self, harness: FeedHarness, *, auto: bool) -> tuple[str, Any, Any]:
        from tests.conftest import now
        from tests.test_feed import account_of, multi_payload_of

        client = harness.client
        stamp = int(now().timestamp())
        checking = account_of(_pay(), account_id="Demo Checking", balance="2500.00")
        broker = account_of([], account_id="BRK-1", balance="100.00", balance_date=stamp)
        broker["holdings"] = list(HELD)
        harness.use_payload(multi_payload_of([checking, broker]))
        cid = harness.connect()
        harness.sync(cid)
        _categories_and_maps(harness, cid)
        _auto(client, auto)
        harness.sync(cid)
        assert _balance(client, "assets.fb") == D("0.00")  # in step: cash 0, the fund 100
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        resp = client.put(
            f"/transactions/{pay['id']}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "3100.00"},
                    {"category": "[assets.fb]", "amount": "-600.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        broker = account_of(
            [_row("c", 2, "600.00", "CONTRIB")],
            account_id="BRK-1",
            balance="700.00",
            balance_date=stamp,
        )
        broker["holdings"] = list(HELD)
        harness.use_payload(multi_payload_of([checking, broker]))
        return cid, checking, broker

    def test_with_automatic_attach_on_no_adjustment_is_posted(self, harness: FeedHarness) -> None:
        cid, _, _ = self._setup(harness, auto=True)
        result = harness.sync(cid)
        assert result["split_backing_attached"] == 1
        assert result.get("balance_true_ups", []) == []
        assert _trueup_statuses() == ["in_step"]
        assert _balance(harness.client, "assets.fb") == D("600.00")

    def test_while_the_card_is_open_the_true_up_waits_and_accepting_needs_none(
        self, harness: FeedHarness
    ) -> None:
        cid, _, _ = self._setup(harness, auto=False)
        client = harness.client
        result = harness.sync(cid)
        assert result["split_backing_attached"] == 0
        assert result.get("balance_true_ups", []) == []
        assert _trueup_statuses() == ["split_card_open"]
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        again = harness.sync(cid)
        assert again.get("balance_true_ups", []) == []
        assert _trueup_statuses() == ["in_step"]
        assert _balance(client, "assets.fb") == D("600.00")

    def test_rejecting_the_card_lets_the_true_up_proceed(self, harness: FeedHarness) -> None:
        cid, _, _ = self._setup(harness, auto=False)
        client = harness.client
        harness.sync(cid)
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        again = harness.sync(cid)
        (adjusted,) = again["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-600.00")
        assert _balance(client, "assets.fb") == D("600.00")


class TestTrueUpHold:
    """The true-up holds back only what open split_backing cards name: the
    rest of a difference is adjusted as usual, so an ignored (snoozed) card
    never stops the account's true-up (final review of #804)."""

    def _broker(
        self,
        harness: FeedHarness,
        rows: list[dict],
        balance: str,
        days_ago: int = 0,
        extra: dict[str, Any] | None = None,
    ) -> None:
        from tests.conftest import now
        from tests.test_feed import account_of, multi_payload_of

        checking = account_of(self.pays, account_id="Demo Checking", balance="2500.00")
        stamp = int((now() - timedelta(days=days_ago)).timestamp())
        broker = account_of(rows, account_id="BRK-1", balance=balance, balance_date=stamp)
        broker["holdings"] = list(HELD)
        broker.update(extra or {})
        harness.use_payload(multi_payload_of([checking, broker]))

    def _start(self, harness: FeedHarness, pays: list[dict], lines: list[str]) -> str:
        """Connect, map, automatic attach off, and split each paycheck with
        one [assets.fb] line of the given amount."""
        self.pays = pays
        self._broker(harness, [], "100.00")
        cid = harness.connect()
        harness.sync(cid)
        _categories_and_maps(harness, cid)
        _auto(harness.client, False)
        harness.sync(cid)
        client = harness.client
        mine = [r for r in _live(client, CHECKING) if r["payee"] == PAYROLL]
        for row, line in zip(sorted(mine, key=lambda r: r["date"]), lines, strict=True):
            gross = str(D("2500.00") - D(line))
            resp = client.put(
                f"/transactions/{row['id']}/split",
                json={
                    "lines": [
                        {"category": "income.salary", "amount": gross},
                        {"category": "[assets.fb]", "amount": line},
                    ]
                },
            )
            assert resp.status_code == 200, resp.text
        return cid

    def _snoozed_with_a_fee(self, harness: FeedHarness) -> tuple[str, dict[str, Any]]:
        """The contribution's card is snoozed; the broker then takes a 50.00
        fee from cash with no row (balance 650.00 against the fund's 100.00)."""
        cid = self._start(harness, _pay(), ["-600.00"])
        client = harness.client
        contrib = [_row("c", 2, "600.00", "CONTRIB")]
        self._broker(harness, contrib, "700.00")
        harness.sync(cid)
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "snooze"})
        assert resp.status_code == 200, resp.text
        self._broker(harness, contrib, "650.00")
        result = harness.sync(cid)
        (adjusted,) = result["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-50.00")  # the fee, not the held 600.00
        (block,) = _trueup_blocks()
        assert (block["status"], D(block["held_for_split_cards"]), block["split_cards"]) == (
            "adjusted",
            D("600.00"),
            1,
        )
        return cid, card

    def test_a_snoozed_card_holds_only_its_amount_and_accepting_leaves_it_in_step(
        self, harness: FeedHarness
    ) -> None:
        cid, card = self._snoozed_with_a_fee(harness)
        client = harness.client
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        for _ in range(2):
            assert harness.sync(cid).get("balance_true_ups", []) == []
            assert _trueup_statuses() == ["in_step"]
        assert _balance(client, "assets.fb") == D("550.00")

    def test_a_snoozed_card_rejected_posts_its_amount_once(self, harness: FeedHarness) -> None:
        cid, card = self._snoozed_with_a_fee(harness)
        client = harness.client
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        (adjusted,) = harness.sync(cid)["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-600.00")
        assert harness.sync(cid).get("balance_true_ups", []) == []
        assert _trueup_statuses() == ["in_step"]
        assert _balance(client, "assets.fb") == D("550.00")

    def test_one_row_offered_for_two_identical_lines_holds_both_until_decided(
        self, harness: FeedHarness
    ) -> None:
        """Two splits wait for 600.00 and one 600.00 row arrives: two cards
        offer it, one per line. Each line holds (the documented, accepted
        case: it only delays the adjustment for the line whose money has not
        arrived); once a card is decided that adjustment posts once."""
        pays = [_row("pay1", 5, "2500.00", PAYROLL), _row("pay2", 4, "2500.00", PAYROLL)]
        cid = self._start(harness, pays, ["-600.00", "-600.00"])
        self._broker(harness, [_row("c", 3, "600.00", "CONTRIB")], "700.00")
        assert harness.sync(cid).get("balance_true_ups", []) == []
        (block,) = _trueup_blocks()
        assert (block["status"], D(block["held_for_split_cards"]), block["split_cards"]) == (
            "split_card_open",
            D("1200.00"),
            2,
        )
        first, _second = _cards(harness.client, "open")
        resp = harness.client.post(
            f"/suggestions/{first['id']}/decide", json={"decision": "accept"}
        )
        assert resp.status_code == 200, resp.text
        (adjusted,) = harness.sync(cid)["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-600.00")  # the line whose money never came
        assert harness.sync(cid).get("balance_true_ups", []) == []

    def test_two_exact_rows_offered_for_one_line_hold_the_line_once(
        self, harness: FeedHarness
    ) -> None:
        """One line, two exact rows, two cards; only one row can be attached,
        so the line's 600.00 is what is counted twice, not 1200.00."""
        cid = self._start(harness, _pay(), ["-600.00"])
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "OTHER DEPOSIT")]
        self._broker(harness, rows, "1300.00")
        assert harness.sync(cid).get("balance_true_ups", []) == []
        (block,) = _trueup_blocks()
        assert (block["status"], D(block["held_for_split_cards"]), block["split_cards"]) == (
            "split_card_open",
            D("600.00"),
            2,
        )

    def test_two_exact_rows_one_accepted_leaves_the_account_in_step(
        self, harness: FeedHarness
    ) -> None:
        cid = self._start(harness, _pay(), ["-600.00"])
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "OTHER DEPOSIT")]
        self._broker(harness, rows, "1300.00")
        harness.sync(cid)
        first, _second = _cards(harness.client, "open")
        resp = harness.client.post(
            f"/suggestions/{first['id']}/decide", json={"decision": "accept"}
        )
        assert resp.status_code == 200, resp.text
        for _ in range(2):
            assert harness.sync(cid).get("balance_true_ups", []) == []
            assert _trueup_statuses() == ["in_step"]

    def test_a_plaid_account_with_an_open_card_obeys_plaids_gates_and_the_hold(
        self, harness: FeedHarness
    ) -> None:
        """A Plaid investment account (#688) states its cash: the hold applies
        only once Plaid's gates let a true-up run, and never lets the account
        post what they forbid. The fund is worth 100.00 and the balance
        700.00, so the balance less holdings is 600.00, the contribution the
        open card names (Plaid's envelope keys on the bundle's account)."""
        from purser.feed.providers import plaid as plaid_provider

        cid = self._start(harness, _pay(), ["-600.00"])
        client = harness.client
        contrib = [_row("c", 2, "600.00", "CONTRIB")]

        def plaid_sync(**keys: Any) -> dict[str, Any]:
            self._broker(harness, contrib, "700.00", extra=keys)
            return harness.sync(cid)

        # Plaid's cash agrees with the balance less holdings: only the held
        # line is left, so nothing posts.
        result = plaid_sync(**{plaid_provider.REPORTED_CASH: "600.00"})
        assert result.get("balance_true_ups", []) == []
        (block,) = _trueup_blocks()
        assert (block["status"], D(block["held_for_split_cards"]), block["split_cards"]) == (
            "split_card_open",
            D("600.00"),
            1,
        )
        # Plaid's cash is a cent away: Plaid's gate refuses before any hold is
        # weighed, and its own reason is recorded.
        assert (
            plaid_sync(**{plaid_provider.REPORTED_CASH: "599.99"}).get("balance_true_ups", []) == []
        )
        (block,) = _trueup_blocks()
        assert block["status"] == "cash_mismatch"
        assert D(block["amount"]) == D("0.01")
        assert "held_for_split_cards" not in block
        # A bundle without the account's holdings, or with unvested units:
        # no true-up, Plaid's reasons, whatever the card holds.
        plaid_sync(**{plaid_provider.HOLDINGS_MISSING: True, plaid_provider.REPORTED_CASH: "0"})
        assert _trueup_statuses() == ["holdings_missing"]
        plaid_sync(**{plaid_provider.UNVESTED: True, plaid_provider.REPORTED_CASH: "600.00"})
        assert _trueup_statuses() == ["unvested_holdings"]
        # Accepted: the row backs the line and the account is in step.
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        for _ in range(2):
            result = plaid_sync(**{plaid_provider.REPORTED_CASH: "600.00"})
            assert result.get("balance_true_ups", []) == []
            assert _trueup_statuses() == ["in_step"]
        assert _balance(client, "assets.fb") == D("600.00")

    def test_two_exact_rows_both_rejected_post_the_line_once(self, harness: FeedHarness) -> None:
        cid = self._start(harness, _pay(), ["-600.00"])
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "OTHER DEPOSIT")]
        self._broker(harness, rows, "1300.00")
        harness.sync(cid)
        for card in _cards(harness.client, "open"):
            resp = harness.client.post(
                f"/suggestions/{card['id']}/decide", json={"decision": "reject"}
            )
            assert resp.status_code == 200, resp.text
        (adjusted,) = harness.sync(cid)["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-600.00")
        assert harness.sync(cid).get("balance_true_ups", []) == []

    def test_a_row_dated_before_the_split_with_the_balance_date_between_holds_nothing(
        self, harness: FeedHarness
    ) -> None:
        """The row is dated three days ago, the split one day ago, the
        broker's balance two days ago: at the balance date only the row is in
        the postings, nothing is counted twice, so nothing is held and the
        account is in step."""
        cid = self._start(harness, [_row("pay", 1, "2500.00", PAYROLL)], ["-600.00"])
        self._broker(harness, [_row("c", 3, "600.00", "CONTRIB")], "700.00", days_ago=2)
        assert harness.sync(cid).get("balance_true_ups", []) == []
        assert len(_cards(harness.client, "open")) == 1
        (block,) = _trueup_blocks()
        assert block["status"] == "in_step" and "held_for_split_cards" not in block

    def test_a_pending_row_a_card_names_is_held(self, harness: FeedHarness) -> None:
        cid = self._start(harness, _pay(), ["-600.00"])
        self._broker(harness, [_row("c", 2, "600.00", "CONTRIB", pending=True)], "700.00")
        assert harness.sync(cid).get("balance_true_ups", []) == []
        (block,) = _trueup_blocks()
        assert (block["status"], D(block["held_for_split_cards"])) == (
            "split_card_open",
            D("600.00"),
        )

    def test_rows_different_cards_name_are_held_together(self, harness: FeedHarness) -> None:
        pays = [_row("pay1", 5, "2500.00", PAYROLL), _row("pay2", 4, "2500.00", PAYROLL)]
        cid = self._start(harness, pays, ["-600.00", "-400.00"])
        rows = [_row("c6", 3, "600.00", "CONTRIB A"), _row("c4", 3, "400.00", "CONTRIB B")]
        self._broker(harness, rows, "1100.00")
        result = harness.sync(cid)
        assert len(_cards(harness.client, "open")) == 2
        assert result.get("balance_true_ups", []) == []
        (block,) = _trueup_blocks()
        assert (block["status"], D(block["held_for_split_cards"]), block["split_cards"]) == (
            "split_card_open",
            D("1000.00"),
            2,
        )


def _categories_and_maps(harness: FeedHarness, cid: str) -> None:
    _auto(harness.client)
    resp = harness.client.post(
        "/categories", json={"name": "Salary", "type": "category_income", "path": "income.salary"}
    )
    assert resp.status_code == 201, resp.text
    for external_id, path, type_ in (
        ("Demo Checking", CHECKING, "checking"),
        ("BRK-1", "assets.fb", "brokerage"),
    ):
        resp = harness.client.post(
            f"/connections/{cid}/map",
            json={
                "external_id": external_id,
                "create": {"name": external_id, "type": type_, "path": path},
            },
        )
        assert resp.status_code == 200, resp.text


class TestCards:
    def test_two_exact_rows_get_a_card_each_and_accepting_one_attaches_it(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "CONTRIB B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": rows})
        assert harness.sync(cid)["split_backing_attached"] == 0  # several: never guessed
        cards = _cards(client, "open")
        assert len(cards) == 2
        assert _balance(client, RETIREMENT) == D("1800.00")  # nothing merged yet
        resp = client.post(f"/suggestions/{cards[0]['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        decided = resp.json()["split_backing"]
        assert decided["transaction_id"] == split_id  # no correction pair
        assert _corrections_of(migrated_engine, split_id) == 0
        assert _balance(client, RETIREMENT) == D("1200.00")
        statuses = sorted(c["status"] for c in _cards(client))
        assert statuses == ["accepted", "withdrawn"]  # the other row backs nothing now
        assert harness.sync(cid)["split_backing_attached"] == 0

    def test_a_rejected_card_is_remembered_on_every_later_import(
        self, harness: FeedHarness
    ) -> None:
        cid, _split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "CONTRIB B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": rows})
        harness.sync(cid)
        first, second = _cards(client, "open")
        resp = client.post(f"/suggestions/{first['id']}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        # Its rival is now the only exact row: the rejection does not make it
        # unique for the automatic step, which still sees two exact rows.
        for _ in range(2):
            assert harness.sync(cid)["split_backing_attached"] == 0
        assert sorted(c["status"] for c in _cards(client)) == ["open", "rejected"]
        refused = client.post(
            f"/suggestions/{second['id']}/decide",
            json={"decision": "reject", "reject_scope": "counterparty"},
        )
        assert refused.status_code == 422
        refused = client.post(
            f"/suggestions/{second['id']}/decide",
            json={"decision": "edit_then_accept", "edits": {"rows": []}},
        )
        assert refused.status_code == 422

    def test_one_row_exact_for_two_lines_gets_a_card_per_line(self, harness: FeedHarness) -> None:
        pays = [_row("pay1", 6, "2500.00", PAYROLL), _row("pay2", 4, "2500.00", PAYROLL)]
        cid = _connect(harness, {"Demo Checking": pays, "Demo 401k": []})
        _auto(harness.client)
        harness.sync(cid)
        client = harness.client
        for pay in [r for r in _live(client, CHECKING) if r["payee"] == PAYROLL]:
            _split_unbacked(client, pay["id"])
        _serve_accounts(
            harness, {"Demo Checking": pays, "Demo 401k": [_row("c", 3, "600.00", "CONTRIB")]}
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        cards = _cards(client, "open")
        assert len(cards) == 2
        assert len({c["draft"]["split_transaction_id"] for c in cards}) == 2

    def test_a_row_that_is_also_a_transfer_candidate_gets_a_card(
        self, harness: FeedHarness
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        checking = [*pay, _row("out", 2, "-600.00", "ACH DEBIT 4471")]
        _serve_accounts(
            harness,
            {"Demo Checking": checking, "Demo 401k": [_row("c", 2, "600.00", "ACH CREDIT 4471")]},
        )
        assert harness.sync(cid)["split_backing_attached"] == 0
        (card,) = _cards(client, "open")
        pairs = client.get(
            "/suggestions", params={"kind": "transfer_pair", "include_snoozed": True}
        ).json()
        assert len(pairs) == 1  # the transfer pass behaves as before
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        # The row now backs the split line: its transfer card is withdrawn.
        assert client.get("/suggestions", params={"kind": "transfer_pair"}).json() == []
        assert _account_line(client, split_id)["unbacked"] is False

    def test_a_days_rows_from_one_fetch_that_sum_exactly_get_one_group_card(
        self, harness: FeedHarness
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        funds = [_row("fa", 2, "250.00", "FUND A"), _row("fb", 2, "350.00", "FUND B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": funds})
        assert harness.sync(cid)["split_backing_attached"] == 0  # a group is never automatic
        (card,) = _cards(client, "open")
        assert len(card["draft"]["rows"]) == 2
        assert "2 rows of" in card["headline"]
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert len(_account_line(client, split_id)["backing_ids"]) == 2
        assert _balance(client, RETIREMENT) == D("600.00")

    def test_a_days_rows_that_do_not_sum_exactly_get_nothing(self, harness: FeedHarness) -> None:
        cid, _ = _paycheck_split(harness, pay := _pay())
        funds = [_row("fa", 2, "250.00", "FUND A"), _row("fb", 2, "300.00", "FUND B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": funds})
        harness.sync(cid)
        assert _cards(harness.client) == []

    def test_a_stale_card_is_withdrawn_when_accepted(self, harness: FeedHarness) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "CONTRIB B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": rows})
        harness.sync(cid)
        first, _second = _cards(client, "open")
        # The person backs the line by hand (same lines, other backing).
        (other,) = [
            r for r in _retirement_rows(client) if r["id"] != first["draft"]["rows"][0]["id"]
        ]
        resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([other["id"]])})
        assert resp.status_code == 200, resp.text
        assert resp.json()["transaction_id"] == split_id
        # The explicit re-split accepted the card naming that row, and the
        # other card is withdrawn at once.
        assert sorted(c["status"] for c in _cards(client)) == ["accepted", "withdrawn"]


class TestARowThatAlreadySettlesSomething:
    """A bank line that settles a hand entry (or a bill) backs no split line:
    settling corrects the bank row and the match stays on the corrected
    original, so the rule reads the whole correction chain
    (``splits.backer_refusals``, ``matching.rows_holding_a_match``) for the
    automatic step, the cards and the explicit backing alike (#627 release
    review M2)."""

    def _settled(self, harness: FeedHarness, *, split_first: bool) -> tuple[str, str, str]:
        """A paycheck, a 600.00 hand entry on the 401(k) and the bank row that
        settles it (``POST /matching/run``): (connection, entry, split). With
        ``split_first`` the paycheck is split, and the row offered as a card,
        before the matching run settles the entry."""
        client = harness.client
        pay = _pay()
        cid = _connect(harness, {"Demo Checking": pay, "Demo 401k": []})
        harness.sync(cid)
        resp = client.post(
            "/transactions",
            json={
                "account": RETIREMENT,
                "category": SALARY,
                "amount": "600.00",
                "date": (today() - timedelta(days=2)).isoformat(),
                "status": "expected",
                "payee": "ROLLOVER CHECK",
            },
        )
        assert resp.status_code == 201, resp.text
        entry_id = resp.json()["id"]
        paycheck = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, paycheck["id"]) if split_first else ""
        _serve_accounts(
            harness, {"Demo Checking": pay, "Demo 401k": [_row("c", 2, "600.00", "ROLLOVER CHECK")]}
        )
        harness.sync(cid)
        if split_first:
            assert [c["status"] for c in _cards(client)] == ["open"]
        run = client.post("/matching/run")
        assert run.status_code == 200, run.text
        assert run.json()["auto_matched"] == 1, run.json()
        assert client.get(f"/transactions/{entry_id}").json()["status"] == "void"  # settled
        (row,) = _retirement_rows(client)
        with purser.db.get_sessionmaker()() as session:
            from purser import matching

            live = matching._load_tx(session, uuid.UUID(row["id"]))
            # The settlement corrected the bank row: its live row holds no
            # match of its own, the chain does.
            assert live.reverses_id is not None
            assert matching.holds_a_match(session, live)
        if not split_first:
            split_id = _split_unbacked(client, paycheck["id"])
        return cid, entry_id, split_id

    def _settled_once(self, harness: FeedHarness, entry_id: str, split_id: str) -> None:
        client = harness.client
        line = _account_line(client, split_id)
        assert line["unbacked"] is True and line["backing_ids"] == []
        assert client.get(f"/transactions/{entry_id}").json()["status"] == "void"
        (row,) = _retirement_rows(client)  # the bank row is still its own row
        # The entry's deposit (its bank row) and the unbacked line's own leg.
        assert _balance(client, RETIREMENT) == D("1200.00")
        found = client.get(
            f"/transactions/{split_id}/split/candidates",
            params={"account": RETIREMENT, "amount": "600.00"},
        ).json()["candidates"]
        assert row["id"] not in [c["id"] for c in found]

    def test_the_automatic_step_never_attaches_it(self, harness: FeedHarness) -> None:
        cid, entry_id, split_id = self._settled(harness, split_first=False)
        _auto(harness.client)
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        assert _cards(harness.client) == []
        self._settled_once(harness, entry_id, split_id)
        with purser.db.get_sessionmaker()() as session:
            from purser import split_backing

            assert split_backing.attach_arrivals(session) == 0  # the daily job's step
            session.rollback()

    def test_no_card_offers_it(self, harness: FeedHarness) -> None:
        cid, entry_id, split_id = self._settled(harness, split_first=False)
        harness.sync(cid)
        assert _cards(harness.client) == []
        self._settled_once(harness, entry_id, split_id)

    def test_a_card_open_before_it_settled_is_withdrawn(self, harness: FeedHarness) -> None:
        """Offered while the row settled nothing; the matching run then
        settles the hand entry with it. The next sync withdraws the card (so
        a brokerage's true-up stops holding its amount back), and accepting
        it is refused as withdrawn, not left open."""
        cid, entry_id, split_id = self._settled(harness, split_first=True)
        client = harness.client
        (card,) = _cards(client, "open")
        harness.sync(cid)
        assert [c["status"] for c in _cards(client)] == ["withdrawn"]
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 422, resp.text
        self._settled_once(harness, entry_id, split_id)

    def test_accepting_a_card_whose_row_settled_since_withdraws_it(
        self, harness: FeedHarness
    ) -> None:
        _cid, entry_id, split_id = self._settled(harness, split_first=True)
        client = harness.client
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 422, resp.text
        assert "withdrawn" in resp.json()["detail"], resp.text
        assert [c["status"] for c in _cards(client)] == ["withdrawn"]
        self._settled_once(harness, entry_id, split_id)

    def test_naming_it_explicitly_is_refused(self, harness: FeedHarness) -> None:
        _cid, entry_id, split_id = self._settled(harness, split_first=False)
        client = harness.client
        (row,) = _retirement_rows(client)
        resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([row["id"]])})
        assert resp.status_code == 422, resp.text
        assert "settles a scheduled transaction" in resp.text
        self._settled_once(harness, entry_id, split_id)


class TestStartingBalanceHorizon:
    """A 401(k) whose history in Purser starts within days of the split, with
    a starting balance from the bank (10600.00, one 600.00 contribution).
    The starting balance stands for what the bank held before its horizon;
    a split line dated before it and a row on or after it are counted on
    different sides of it, and so are a line and a row the starting balance
    already counted both of. Attaching such a row would take the line's
    amount out of the account's balance for good, so it is neither attached
    nor offered, and naming it is refused in words (#627 release review M3)."""

    BANK = "10600.00"

    def _start(self, harness: FeedHarness, *, split_before_set: bool) -> tuple[str, str, str]:
        """(connection, split, 401(k) account id). The contribution arrives in
        the first sync. With ``split_before_set`` the paycheck is split before
        the starting balance is set (both counted, one horizon); otherwise
        after (the split dated before the horizon, the row on it)."""
        from tests.conftest import now
        from tests.test_feed import account_of, multi_payload_of
        from tests.test_splits_feed import _categories, _map

        client = harness.client
        stamp = int(now().timestamp())
        harness.use_payload(
            multi_payload_of(
                [
                    account_of(_pay(), account_id="Demo Checking", balance="2500.00"),
                    account_of(
                        [_row("c", 2, "600.00", "CONTRIB")],
                        account_id="Demo 401k",
                        balance=self.BANK,
                        balance_date=stamp,
                    ),
                ]
            )
        )
        cid = harness.connect()
        _categories(client)
        _map(harness, cid, "Demo Checking", CHECKING, "checking")
        _map(harness, cid, "Demo 401k", RETIREMENT, "savings")
        harness.sync(cid)
        account = next(a["id"] for a in client.get("/accounts").json() if a["path"] == RETIREMENT)
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"]) if split_before_set else ""
        resp = client.post(f"/accounts/{account}/starting-balance", json={})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "set", resp.text
        if not split_before_set:
            split_id = _split_unbacked(client, pay["id"])
        harness.sync(cid)  # the starting balance follows the split's leg
        assert _balance(client, RETIREMENT) == D(self.BANK)
        return cid, split_id, account

    def _contribution(self, client: TestClient) -> dict[str, Any]:
        (row,) = [r for r in _retirement_rows(client) if r["payee"] == "CONTRIB"]
        return row

    def _unchanged(self, harness: FeedHarness, cid: str, split_id: str) -> None:
        client = harness.client
        assert _account_line(client, split_id)["unbacked"] is True
        assert _balance(client, RETIREMENT) == D(self.BANK)
        harness.sync(cid)
        assert _balance(client, RETIREMENT) == D(self.BANK)

    @pytest.mark.parametrize("split_before_set", [False, True])
    def test_no_card_is_offered(self, harness: FeedHarness, split_before_set: bool) -> None:
        cid, split_id, _ = self._start(harness, split_before_set=split_before_set)
        assert _cards(harness.client) == []
        self._unchanged(harness, cid, split_id)

    @pytest.mark.parametrize("split_before_set", [False, True])
    def test_the_automatic_step_attaches_nothing(
        self, harness: FeedHarness, split_before_set: bool
    ) -> None:
        cid, split_id, _ = self._start(harness, split_before_set=split_before_set)
        _auto(harness.client)
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        self._unchanged(harness, cid, split_id)

    @pytest.mark.parametrize("split_before_set", [False, True])
    def test_naming_the_row_is_refused_in_words(
        self, harness: FeedHarness, split_before_set: bool
    ) -> None:
        cid, split_id, _ = self._start(harness, split_before_set=split_before_set)
        client = harness.client
        row = self._contribution(client)
        for dry_run in (True, False):
            resp = client.put(
                f"/transactions/{split_id}/split",
                json={"lines": _lines([row["id"]]), "dry_run": dry_run},
            )
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert "starting balance" in detail and "set the starting balance again" in detail
        found = client.get(
            f"/transactions/{split_id}/split/candidates",
            params={"account": RETIREMENT, "amount": "600.00"},
        ).json()["candidates"]
        assert row["id"] not in [c["id"] for c in found]
        self._unchanged(harness, cid, split_id)

    def test_the_remedy_removes_backs_and_sets_again(self, harness: FeedHarness) -> None:
        """What the refusal says to do keeps the account at the bank's figure."""
        cid, split_id, account = self._start(harness, split_before_set=False)
        client = harness.client
        row = self._contribution(client)
        assert client.delete(f"/accounts/{account}/starting-balance").status_code == 200
        resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([row["id"]])})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"/accounts/{account}/starting-balance", json={})
        assert resp.status_code == 200, resp.text
        assert _balance(client, RETIREMENT) == D(self.BANK)
        harness.sync(cid)
        assert _balance(client, RETIREMENT) == D(self.BANK)

    def test_a_line_attached_before_the_starting_balance_then_undone_says_what_happened(
        self, harness: FeedHarness
    ) -> None:
        """Attach, set the starting balance, Undo, name the row again: the
        refusal speaks of the line the starting balance counted, never of a
        row "beside" it (the row was attached then), and the remedy still
        keeps the account at the bank's figure (#979)."""
        from tests.conftest import now
        from tests.test_feed import account_of, multi_payload_of
        from tests.test_splits_feed import _categories, _map

        client = harness.client
        stamp = int(now().timestamp())
        harness.use_payload(
            multi_payload_of(
                [
                    account_of(_pay(), account_id="Demo Checking", balance="2500.00"),
                    account_of(
                        [_row("c", 2, "600.00", "CONTRIB")],
                        account_id="Demo 401k",
                        balance=self.BANK,
                        balance_date=stamp,
                    ),
                ]
            )
        )
        cid = harness.connect()
        _categories(client)
        _map(harness, cid, "Demo Checking", CHECKING, "checking")
        _map(harness, cid, "Demo 401k", RETIREMENT, "savings")
        harness.sync(cid)
        account = next(a["id"] for a in client.get("/accounts").json() if a["path"] == RETIREMENT)
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"])
        harness.sync(cid)
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert client.post(f"/accounts/{account}/starting-balance", json={}).status_code == 200
        assert _balance(client, RETIREMENT) == D(self.BANK)
        assert client.post(f"/suggestions/{card['id']}/undo").status_code == 200
        row = self._contribution(client)
        resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([row["id"]])})
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "the line was already in the ledger when" in detail, detail
        assert "beside" not in detail and "set the starting balance again" in detail
        assert client.delete(f"/accounts/{account}/starting-balance").status_code == 200
        resp = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([row["id"]])})
        assert resp.status_code == 200, resp.text
        assert client.post(f"/accounts/{account}/starting-balance", json={}).status_code == 200
        assert _balance(client, RETIREMENT) == D(self.BANK)

    def test_a_line_and_row_after_the_horizon_attach_as_before(self, harness: FeedHarness) -> None:
        """The usual case: the starting balance set before the split, from an
        older row, and the contribution arriving later: offered and attached,
        and the account reads the bank's balance."""
        from tests.conftest import now
        from tests.test_feed import account_of, multi_payload_of
        from tests.test_splits_feed import _categories, _map

        client = harness.client
        stamp = int(now().timestamp())

        def serve(rows: list[dict], balance: str) -> None:
            harness.use_payload(
                multi_payload_of(
                    [
                        account_of(_pay(), account_id="Demo Checking", balance="2500.00"),
                        account_of(
                            rows, account_id="Demo 401k", balance=balance, balance_date=stamp
                        ),
                    ]
                )
            )

        older = [_row("o", 10, "100.00", "DIVIDEND")]
        serve(older, "10000.00")
        cid = harness.connect()
        _categories(client)
        _map(harness, cid, "Demo Checking", CHECKING, "checking")
        _map(harness, cid, "Demo 401k", RETIREMENT, "savings")
        harness.sync(cid)
        account = next(a["id"] for a in client.get("/accounts").json() if a["path"] == RETIREMENT)
        assert client.post(f"/accounts/{account}/starting-balance", json={}).status_code == 200
        pay = next(r for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
        split_id = _split_unbacked(client, pay["id"])
        serve([*older, _row("c", 2, "600.00", "CONTRIB")], "10600.00")
        harness.sync(cid)
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert _account_line(client, split_id)["unbacked"] is False
        assert _balance(client, RETIREMENT) == D("10600.00")
        harness.sync(cid)
        assert _balance(client, RETIREMENT) == D("10600.00")


class TestBackingOnlyResplit:
    def test_attach_and_detach_by_resplitting_write_no_correction_pair(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid, split_id = _paycheck_split(harness, pay := _pay())
        client = harness.client
        rows = [_row("c1", 3, "600.00", "CONTRIB A"), _row("c2", 2, "600.00", "CONTRIB B")]
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": rows})
        harness.sync(cid)
        row_id = _retirement_rows(client)[0]["id"]
        attached = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([row_id])})
        assert attached.status_code == 200, attached.text
        assert attached.json()["replaces_id"] is None
        detached = client.put(f"/transactions/{split_id}/split", json={"lines": _lines([])})
        assert detached.status_code == 200, detached.text
        body = detached.json()
        assert body["transaction_id"] == split_id and len(body["restored_ids"]) == 1
        assert _corrections_of(migrated_engine, split_id) == 0
        # The detach is remembered as a rejection of that row for that line.
        rejected = [c for c in _cards(client) if c["status"] == "rejected"]
        assert len(rejected) == 1
        assert _balance(client, RETIREMENT) == D("1800.00")

    def test_a_lines_changing_resplit_still_writes_a_correction_pair(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        _, split_id = _paycheck_split(harness, _pay())
        resp = harness.client.put(
            f"/transactions/{split_id}/split",
            json={"lines": _lines([], amount="-700.00", gross="4100.00")},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["replaces_id"] == split_id
        assert _corrections_of(migrated_engine, split_id) == 1


class TestRegisterBadge:
    def test_an_unbacked_line_past_the_window_is_badged(self, harness: FeedHarness) -> None:
        pay = [_row("pay", 12, "2500.00", PAYROLL)]
        _, split_id = _paycheck_split(harness, pay)
        items = harness.client.get(
            "/transactions", params={"account": CHECKING, "status": ["posted"]}
        ).json()["items"]
        (split,) = [i for i in items if i["id"] == split_id]
        assert split["split_unbacked"] is True

    def test_a_recent_split_is_not_badged_yet(self, harness: FeedHarness) -> None:
        _, split_id = _paycheck_split(harness, _pay())
        items = harness.client.get(
            "/transactions", params={"account": CHECKING, "status": ["posted"]}
        ).json()["items"]
        (split,) = [i for i in items if i["id"] == split_id]
        assert split["split_unbacked"] is False


def _uuid(value: str) -> uuid.UUID:
    return uuid.UUID(value)


# ---------------------------------------------------------------------------
# Property: over random sequences of split, arrival (posted or pending, a
# contribution or an unrelated deposit of the same amount, one fetch's fund
# rows, a transfer's other side a sync later, another paycheck from the same
# payer), the setting turned on or off, import, card accept/reject/undo,
# explicit attach, detach, re-split and un-split:
#   - every automatic attach was allowed at that moment (the setting on; the
#     row posted, the one exact row for its line, the line the only line it
#     is exact for, no transfer reading, no nearer paycheck, not rejected);
#   - no automatic attach is left whose row the transfer planner would pair;
#   - no row is counted or claimed twice, re-import adds nothing, the step
#     is idempotent, group cards are whole same-day same-fetch sets that sum
#     exactly, and un-split restores exactly what was merged.
# ---------------------------------------------------------------------------

AMOUNTS = (D("600.00"), D("400.00"), D("250.00"))
_arrive = st.tuples(
    st.just("arrive"),
    st.sampled_from((0, 0, 1, 2)),  # mostly 600.00, the lines' usual amount
    st.integers(-3, 3),
    st.sampled_from((False, False, True)),  # pending a third of the time
    st.sampled_from((True, True, False)),  # an unrelated same-amount deposit a third
    st.sampled_from((True, True, False)),  # a sync right away, or with the next row
)
_ops = st.tuples(
    st.booleans(),  # the setting at the start
    # Both paychecks split before anything arrives (the usual order), or
    # left to the ops (a split made after its row arrived).
    st.one_of(
        st.tuples(st.integers(0, 1), st.integers(0, 1)),
        st.tuples(st.integers(0, 1), st.integers(0, 1)),
        st.none(),
    ),
    st.lists(
        st.one_of(
            _arrive,
            _arrive,
            _arrive,
            st.tuples(st.just("split"), st.integers(0, 1), st.integers(0, 1)),
            st.tuples(st.just("split"), st.integers(0, 1), st.integers(0, 1)),
            st.tuples(st.just("funds"), st.integers(-2, 2)),
            st.tuples(st.just("counter"), st.integers(0, 5)),
            st.tuples(st.just("paycheck"), st.integers(-3, 3)),
            st.tuples(st.just("setting"), st.booleans()),
            st.tuples(st.just("import")),
            st.tuples(st.just("accept"), st.integers(0, 3)),
            st.tuples(st.just("reject"), st.integers(0, 3)),
            st.tuples(st.just("undo"), st.integers(0, 3)),
            st.tuples(st.just("attach"), st.integers(0, 1), st.integers(0, 5)),
            st.tuples(st.just("detach"), st.integers(0, 1)),
            st.tuples(st.just("unsplit"), st.integers(0, 1)),
            st.tuples(st.just("settle"), st.integers(0, 5)),
        ),
        min_size=6,
        max_size=16,
    ),
)
PAYER = "EXAMPLE PAYROLL"


class _World:
    """The ledger a sequence acts on, with what it expects of it."""

    def __init__(self, engine: Engine, auto: bool) -> None:
        from purser import appsettings
        from purser.models import ApiToken, User

        self.engine = engine
        self.tag = uuid.uuid4().hex[:8]
        self.hashes: dict[str, tuple[Decimal, str]] = {}  # hash -> (amount, status)
        self.payees: dict[str, Any] = {}
        self.arrived: list[tuple[str, Decimal, Any]] = []  # 401(k) rows: (id, amount, date)
        self.seq = 0
        with engine.begin() as conn:
            for name, type_, path in (
                ("Everyday", "checking", CHECKING),
                ("Example 401(k)", "brokerage", RETIREMENT),
                ("Salary", "category_income", "income.salary"),
                ("Uncategorized", "category_expense", "expenses.uncategorized"),
            ):
                conn.execute(
                    text(
                        "INSERT INTO accounts (name, type, is_virtual, path) "
                        "VALUES (:n, :t, :v, :p)"
                    ),
                    {"n": name, "t": type_, "v": type_.startswith("category"), "p": path},
                )
        with purser.db.get_sessionmaker()() as session:
            user = User(email=f"prop_{self.tag}@example.com")
            session.add(user)
            session.flush()
            token = ApiToken(
                user_id=user.id, name="prop", token_hash=uuid.uuid4().hex, scopes=["read", "write"]
            )
            session.add(token)
            appsettings.set_values(
                session, {"split_backing_auto_attach": auto}, actor_token_id=None
            )
            session.commit()
            appsettings.invalidate()
            self.token_id = token.id
        # Two paychecks from one payer, the same amount: two identical splits
        # are possible, and each is the other's "nearer paycheck" until split.
        self.pays = [
            self._bank(CHECKING, D("2500.00"), today() - timedelta(days=d), "posted", PAYER)
            for d in (5, 3)
        ]
        self.amount: dict[int, Decimal] = {}  # pay index -> its [401k] line's leg

    def _payee(self, conn: Any, name: str) -> Any:
        from purser import crypto
        from purser.core import ledger as core

        if name not in self.payees:
            self.payees[name] = conn.execute(
                text("INSERT INTO payees (name_enc, name_bidx) VALUES (:ne, :nb) RETURNING id"),
                {"ne": crypto.encrypt(name), "nb": crypto.blind_index(core.normalize_payee(name))},
            ).scalar_one()
        return self.payees[name]

    def _bank(
        self, path: str, amount: Decimal, on: Any, status: str, payee: str, fetch: Any = None
    ) -> str:
        """A bank row as the importer writes it: its own identity, the
        payer's one payee row, and the fetch that delivered it."""
        from purser import crypto

        self.seq += 1
        content_hash = f"{self.tag}-{self.seq}"
        self.hashes[content_hash] = (amount, status)
        with self.engine.begin() as conn:
            payee_id = self._payee(conn, payee)
            tx_id = conn.execute(
                text(
                    "INSERT INTO transactions (date, payee_id, description_enc, status, origin,"
                    " content_hash, source_fetch_id) VALUES (:d, :p, :desc, :s, 'import', :h, :f)"
                    " RETURNING id"
                ),
                {
                    "d": on,
                    "p": payee_id,
                    "desc": crypto.encrypt(payee),
                    "s": status,
                    "h": content_hash,
                    "f": fetch,
                },
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO postings (transaction_id, account_id, amount, currency) SELECT"
                    " :t, id, CASE WHEN path = :real THEN :amt ELSE -CAST(:amt AS NUMERIC) END,"
                    " 'USD' FROM accounts WHERE path IN (:real, 'expenses.uncategorized')"
                ),
                {"t": tx_id, "real": path, "amt": str(amount)},
            )
        if path == RETIREMENT:
            self.arrived.append((str(tx_id), amount, on))
        return str(tx_id)

    def _merged(self) -> set[str]:
        with self.engine.connect() as conn:
            return {
                str(i)
                for i in conn.execute(
                    text(
                        "SELECT t.id FROM transactions t JOIN transactions s ON s.id = "
                        "t.superseded_by WHERE t.status = 'void' AND s.split_account_id IS NOT NULL"
                    )
                ).scalars()
            }

    def _fetch(self) -> Any:
        # Encrypted like any archived payload: raw_fetches rows are never
        # deleted, and a later test that rotates the key reads every one.
        from purser import crypto

        with self.engine.begin() as conn:
            return conn.execute(
                text(
                    "INSERT INTO raw_fetches (content_hash, payload_enc, source) "
                    "VALUES (:h, :p, 'qif') RETURNING id"
                ),
                {"h": uuid.uuid4().hex, "p": crypto.encrypt("synthetic")},
            ).scalar_one()

    def token(self, session: Any) -> Any:
        from purser.models import ApiToken

        return session.get(ApiToken, self.token_id)

    def head(self, session: Any, index: int) -> Any:
        from purser import lineage as bank_lineage
        from purser.models import Transaction

        pay = uuid.UUID(self.pays[index])
        return session.get(Transaction, bank_lineage.current_rows(session, [pay])[pay])

    def lines(self, index: int, backing: tuple[uuid.UUID, ...] = ()) -> list[Any]:
        from purser import splits

        x = self.amount[index]
        return [
            splits.LineInput(target="income.salary", amount=D("2500.00") + x),
            splits.LineInput(target=f"[{RETIREMENT}]", amount=-x, backing_ids=backing),
        ]

    def apply(self, op: tuple[Any, ...]) -> None:
        from purser import appsettings, split_backing, splits
        from purser import suggestions as suggestions_service
        from purser.ledger import LedgerError

        kind = op[0]
        base = today() - timedelta(days=4)
        if kind == "arrive":
            # A contribution, or an unrelated deposit of the same amount.
            payee = "CONTRIBUTION" if op[4] else "UNRELATED DEPOSIT"
            status = "pending" if op[3] else "posted"
            self._bank(RETIREMENT, AMOUNTS[op[1]], base + timedelta(days=op[2]), status, payee)
            return self.sync() if op[5] else None
        if kind == "funds":
            # One fetch's per-fund rows of one day, summing to 600.00.
            fetch, on = self._fetch(), base + timedelta(days=op[1])
            for part in (D("250.00"), D("350.00")):
                self._bank(RETIREMENT, part, on, "posted", "FUND", fetch)
            return self.sync()
        if kind == "counter":
            # A transfer's other side, a sync after its 401(k) side.
            if not self.arrived:
                return None
            # Most usefully a row the step attached: its other side arriving
            # is what the recheck must catch.
            merged = self._merged()
            pool = [a for a in self.arrived if a[0] in merged] or self.arrived
            _, amount, on = pool[op[1] % len(pool)]
            self._bank(CHECKING, -amount, on, "posted", "ACH DEBIT")
            return self.sync()
        if kind == "paycheck":
            self._bank(CHECKING, D("2500.00"), base + timedelta(days=op[1]), "posted", PAYER)
            return self.sync()
        if kind == "import":
            return self.sync()
        with purser.db.get_sessionmaker()() as session:
            token = self.token(session)
            try:
                if kind == "setting":
                    appsettings.set_values(
                        session, {"split_backing_auto_attach": op[1]}, actor_token_id=None
                    )
                    session.commit()
                    appsettings.invalidate()
                    return None
                if kind == "split":
                    head = self.head(session, op[1])
                    if head.split_account_id is None:
                        self.amount[op[1]] = AMOUNTS[op[2]]
                        splits.split_transaction(
                            session, tx_id=head.id, lines=self.lines(op[1]), token=token
                        )
                elif kind in ("accept", "reject", "undo"):
                    status = "accepted" if kind == "undo" else "open"
                    cards = list(
                        session.execute(
                            text(
                                "SELECT id FROM suggestions WHERE kind = 'split_backing' "
                                "AND status = :s ORDER BY created_at, id"
                            ),
                            {"s": status},
                        ).scalars()
                    )
                    if not cards:
                        return None
                    card_id = cards[op[1] % len(cards)]
                    if kind == "undo":
                        suggestions_service.undo_match_decision(
                            session, suggestion_id=card_id, token=token
                        )
                    else:
                        suggestions_service.decide(
                            session,
                            suggestion_id=card_id,
                            decision="accept" if kind == "accept" else "reject",
                            token=token,
                        )
                elif kind == "attach":
                    head = self.head(session, op[1])
                    open_lines = split_backing.lines_of(session, head)
                    if head.split_account_id is None or not open_lines:
                        return None
                    rows = split_backing.eligible_rows(session, open_lines[0])
                    exact = [r for r in rows if split_backing._leg(r) == open_lines[0].ref.leg]
                    if not exact:
                        return None
                    row = exact[op[2] % len(exact)]
                    splits.split_transaction(
                        session, tx_id=head.id, lines=self.lines(op[1], (row.id,)), token=token
                    )
                elif kind == "settle":
                    # A hand entry on the 401(k) that an arrived row settles:
                    # the settlement corrects the bank row and the match stays
                    # on the corrected original (decision 177).
                    from purser import ledger as ledger_service
                    from purser import matching
                    from purser.core import ledger as core

                    free = [
                        row
                        for row in (
                            matching._load_tx(session, uuid.UUID(a[0])) for a in self.arrived
                        )
                        if row.status == "posted"
                        and row.superseded_by is None
                        and not matching.holds_a_match(session, row)
                    ]
                    if not free:
                        return None
                    row = free[op[1] % len(free)]
                    entry = ledger_service.create_flat_transaction(
                        session,
                        account_ref=RETIREMENT,
                        category_ref="income.salary",
                        amount=split_backing._leg(row),
                        date=row.date,
                        payee_name="ROLLOVER",
                        requested_status=core.Status.EXPECTED,
                        origin=core.Origin.HUMAN,
                        token=token,
                    )
                    matching.manual_match(
                        session, expected_id=entry.id, posted_id=row.id, token=token
                    )
                elif kind in ("detach", "unsplit"):
                    head = self.head(session, op[1])
                    if head.split_account_id is None:
                        return None
                    if kind == "detach":
                        splits.split_transaction(
                            session, tx_id=head.id, lines=self.lines(op[1]), token=token
                        )
                    else:
                        splits.unsplit_transaction(session, tx_id=head.id, token=token)
                session.commit()
            except LedgerError:
                session.rollback()
        return None

    def allowed(self, session: Any) -> set[tuple[str, str, Decimal, str]]:
        """What the automatic step may attach now: (split, line target,
        line amount, row) for every line whose one exact row is posted,
        exact for no other line, read as no transfer, nearer no other
        paycheck, settling nothing on its bank line and not rejected — and
        nothing while the setting is off."""
        from purser import matching, split_backing

        if not split_backing.auto_attach_enabled():
            return set()
        lines = split_backing.open_lines(session)
        survey = split_backing._survey(session, lines)
        claims = split_backing._transfer_claims(session)
        rejected = set(
            session.execute(
                text(
                    "SELECT fingerprint FROM suggestions WHERE kind = 'split_backing' "
                    "AND status = 'rejected'"
                )
            ).scalars()
        )
        out: set[tuple[str, str, Decimal, str]] = set()
        for line in lines:
            rows = survey.exact[line.key]
            if len(rows) != 1 or survey.exact_for[rows[0].id] != {line.key}:
                continue
            row = rows[0]
            if row.status != "posted" or row.id in claims:
                continue
            # The documented rule, read on its own: a bank line that settles
            # a hand entry or a bill (on any row of its chain) backs nothing.
            if matching.holds_a_match(session, row):
                continue
            if split_backing._nearer_paycheck(session, line, row):
                continue
            key = split_backing.bank_keys(session, [row.id])[row.id]
            if split_backing._fingerprint(line, [key]) in rejected:
                continue
            out.add((str(line.head.id), line.ref.target, line.ref.amount, str(row.id)))
        return out

    def sync(self) -> None:
        """What an import runs for split backing — the recheck, the
        automatic step, the cards — checked against what was allowed."""
        from purser import split_backing
        from purser.models import Event

        with purser.db.get_sessionmaker()() as session:
            split_backing.recheck_automatic(session)
            session.flush()
            allowed = self.allowed(session)
            seen = {e.id for e in session.query(Event).filter(Event.type.like("transaction.%"))}
            split_backing.attach_arrivals(session)
            split_backing.sync_cards(session)
            session.flush()
            for event in session.query(Event).filter(
                Event.type == "transaction.split_backing_added"
            ):
                if event.id in seen or not event.payload.get("automatic"):
                    continue
                attached = (
                    event.payload["transaction_id"],
                    event.payload["line"],
                    D(event.payload["line_amount"]),
                    event.payload["to_id"],
                )
                assert attached in allowed, f"an automatic attach was not allowed: {attached}"
            # Running it again changes nothing: the step is idempotent.
            assert split_backing.attach_arrivals(session) == 0
            # No automatic attach is left whose row is now one side of a transfer.
            for card in session.query(Suggestion).filter(
                Suggestion.kind == "split_backing",
                Suggestion.status == "accepted",
                Suggestion.source == "automatic",
            ):
                found = split_backing._attached_rows(session, card)
                if found is not None:
                    assert not any(split_backing._would_pair(session, r) for r in found[1])
            session.commit()

    def check(self) -> None:
        """The invariants that hold after every step."""
        from purser import splits
        from purser.models import Transaction

        with self.engine.connect() as conn:
            unbalanced = conn.execute(
                text(
                    "SELECT COUNT(*) FROM (SELECT p.transaction_id FROM postings p JOIN "
                    "transactions t ON t.id = p.transaction_id WHERE t.status IN "
                    "('pending', 'posted') GROUP BY p.transaction_id, p.currency "
                    "HAVING SUM(p.amount) <> 0) x"
                )
            ).scalar()
            assert unbalanced == 0
            held = dict(
                conn.execute(
                    text(
                        "SELECT content_hash, COUNT(*) FROM transactions "
                        "WHERE content_hash LIKE :t GROUP BY content_hash"
                    ),
                    {"t": f"{self.tag}-%"},
                ).all()
            )
        # Every bank line is held by exactly one row: re-import adds nothing.
        assert held == dict.fromkeys(self.hashes, 1)
        retirement = {h for h, path in self._accounts().items() if path == RETIREMENT}
        with purser.db.get_sessionmaker()() as session:
            live_splits = [
                t
                for t in session.query(Transaction).filter(
                    Transaction.split_account_id.is_not(None),
                    Transaction.status.in_(("pending", "posted")),
                    Transaction.superseded_by.is_(None),
                )
                if not session.query(Transaction).filter(Transaction.reverses_id == t.id).count()
            ]
            claimed: list[uuid.UUID] = []
            for split in live_splits:
                for line in splits.describe_lines(session, split):
                    claimed.extend(line.get("backing_ids", []))
            assert len(claimed) == len(set(claimed))  # no row backs two lines
            counted: dict[str, int] = {}
            for t in session.query(Transaction).filter(Transaction.content_hash.in_(retirement)):
                live = t.status in ("pending", "posted") and t.superseded_by is None
                merged = t.status == "void" and t.id in claimed
                assert not (live and merged)
                if live or merged:
                    counted[t.content_hash] = counted.get(t.content_hash, 0) + 1
            # Every 401(k) row counts exactly once, or is one side of a transfer.
            linked = {
                t.content_hash
                for t in session.query(Transaction).filter(
                    Transaction.content_hash.in_(retirement), Transaction.status == "void"
                )
                if t.id not in claimed
            }
            assert {h: n for h, n in counted.items()} == dict.fromkeys(retirement - linked, 1)
            # A group card is a whole same-day, same-fetch set summing exactly.
            for card in session.query(Suggestion).filter(
                Suggestion.kind == "split_backing", Suggestion.status == "open"
            ):
                draft = card.draft
                if len(draft["rows"]) > 1:
                    assert len({r["date"] for r in draft["rows"]}) == 1
                    total = sum((D(r["amount"]) for r in draft["rows"]), D(0))
                    assert total == -D(draft["line_amount"])

    def _accounts(self) -> dict[str, str]:
        with self.engine.connect() as conn:
            return dict(
                conn.execute(
                    text(
                        "SELECT DISTINCT t.content_hash, a.path::text FROM transactions t "
                        "JOIN postings p ON p.transaction_id = t.id JOIN accounts a "
                        "ON a.id = p.account_id WHERE t.content_hash LIKE :t AND NOT a.is_virtual"
                        " AND a.path IN (:c, :r)"
                    ),
                    {"t": f"{self.tag}-%", "c": CHECKING, "r": RETIREMENT},
                ).all()
            )

    def unsplit_all_and_check(self) -> None:
        """Un-split after the whole sequence restores exactly the rows that
        were merged, each with its prior status."""
        from purser import splits

        with purser.db.get_sessionmaker()() as session:
            token = self.token(session)
            for index in range(len(self.pays)):
                head = self.head(session, index)
                if head.split_account_id is not None:
                    splits.unsplit_transaction(session, tx_id=head.id, token=token)
            session.commit()
        accounts = self._accounts()
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT t.content_hash, t.status, p.amount FROM transactions t "
                    "JOIN postings p ON p.transaction_id = t.id JOIN accounts a "
                    "ON a.id = p.account_id WHERE t.content_hash LIKE :t AND NOT a.is_virtual"
                    " AND a.path = :r AND t.superseded_by IS NULL"
                ),
                {"t": f"{self.tag}-%", "r": RETIREMENT},
            ).all()
        restored = {h: (D(amount), status) for h, status, amount in rows}
        expected = {
            h: v for h, v in self.hashes.items() if accounts.get(h) == RETIREMENT and h in restored
        }
        assert restored == expected
        # Nothing on the 401(k) is still merged into a split.
        for h, path in accounts.items():
            if path == RETIREMENT:
                assert h in restored or self._in_transfer(h)

    def _in_transfer(self, content_hash: str) -> bool:
        with self.engine.connect() as conn:
            return bool(
                conn.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM transactions t JOIN transactions s "
                        "ON s.id = t.superseded_by WHERE t.content_hash = :h AND "
                        "s.split_account_id IS NULL)"
                    ),
                    {"h": content_hash},
                ).scalar()
            )


class TestProperties:
    @settings(
        max_examples=100,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(case=_ops)
    # Each case the automatic step must refuse or take back, always run, so
    # removing any one of its conditions fails this property (#627 review).
    # A unique, posted contribution while the setting is on: attached.
    @example(case=(True, (0, 1), [("arrive", 0, 0, False, True, True), ("import",)]))
    # ... while the setting is off: a card.
    @example(case=(False, (0, 1), [("arrive", 0, 0, False, True, True), ("import",)]))
    # A pending row: a card.
    @example(case=(True, (0, 1), [("arrive", 0, 0, True, True, True), ("import",)]))
    # An unrelated deposit of the same amount beside it: two exact rows.
    @example(
        case=(
            True,
            (0, 1),
            [("arrive", 0, 0, False, False, False), ("arrive", 0, 1, False, True, True)],
        )
    )
    # Two identical splits: one row exact for two lines.
    @example(case=(True, (0, 0), [("arrive", 0, 0, False, True, True), ("import",)]))
    # A split made after its row; the other paycheck still unsplit is nearer.
    @example(
        case=(True, None, [("arrive", 0, -1, False, True, True), ("split", 1, 0), ("import",)])
    )
    # A split made after its row, with no nearer paycheck: attached.
    @example(
        case=(True, None, [("arrive", 0, 1, False, True, True), ("split", 1, 0), ("split", 0, 1)])
    )
    # A transfer's other side arriving a sync after the attach: taken back.
    @example(
        case=(True, (0, 1), [("arrive", 0, 0, False, False, True), ("counter", 0), ("import",)])
    )
    # A transfer candidate when the step runs: a card.
    @example(
        case=(True, (0, 1), [("arrive", 0, 0, False, False, False), ("counter", 0), ("import",)])
    )
    # A detach (undo) is remembered: never attached again.
    @example(case=(True, (0, 1), [("arrive", 0, 0, False, True, True), ("undo", 0), ("import",)]))
    # A contribution that settles a hand entry before the import: never attached.
    @example(
        case=(True, (0, 1), [("arrive", 0, 0, False, True, False), ("settle", 0), ("import",)])
    )
    # One fetch's fund rows summing to the line: a group card, accepted.
    @example(case=(True, (0, 1), [("funds", 0), ("accept", 0), ("import",)]))
    def test_every_automatic_attach_was_allowed_and_nothing_counts_twice(
        self,
        migrated_engine: Engine,
        case: tuple[bool, tuple[int, int] | None, list[tuple[Any, ...]]],
    ) -> None:
        auto, first, ops = case
        reset_db(migrated_engine)
        world = _World(migrated_engine, auto)
        if first is not None:
            world.apply(("split", 0, first[0]))
            world.apply(("split", 1, first[1]))
        for op in ops:
            world.apply(op)
            world.check()
        world.apply(("import",))
        world.check()
        world.unsplit_all_and_check()
