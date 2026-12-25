import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Event, current_thread
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import (
    digest,
    due_entries,
    lineage,
    locks,
    matching,
    networth,
    schedules,
    suggestions,
    transfers,
)
from purser.feed import reconcile
from purser.ledger import LedgerError
from purser.models import Account, ApiToken, AuditLog, Match, Suggestion, Transaction
from tests.conftest import PinnedClock, today
from tests.revision_rows import live_revision_id
from tests.test_feed import (
    FeedHarness,
    _drift_events,
    _recent_epoch,
    account_of,
    multi_payload_of,
    payload_of,
)
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_hand_entry_settlement import (
    CHECKING,
    DINING,
    UNCATEGORIZED,
    UTILITIES,
    _balances,
    _category_totals,
    _connect,
    _entry,
    _feed,
    _register,
    _seed,
    _session,
)
from tests.test_historical_edits import apply, preview

CARD = "liabilities.example_card"


def _view(client: TestClient, account: str, view: str) -> dict[str, dict]:
    response = client.get("/transactions", params={"account": account, "status": view})
    assert response.status_code == 200, response.text
    return {row["id"]: row for row in response.json()["items"]}


def _balance(client: TestClient, account: str) -> Decimal:
    accounts = client.get("/accounts")
    assert accounts.status_code == 200, accounts.text
    account_id = next(row["id"] for row in accounts.json() if row["path"] == account)
    response = client.get(f"/accounts/{account_id}/balance")
    assert response.status_code == 200, response.text
    return Decimal(response.json()["balance"])


def _schedule(client: TestClient, **overrides: object) -> str:
    body: dict[str, object] = {
        "name": "Example obligation",
        "account": CHECKING,
        "amount": "-38.40",
        "dtstart": today().isoformat(),
        "once": True,
    }
    body.update(overrides)
    response = client.post("/schedules", json=body)
    assert response.status_code == 201, response.text
    detail = client.get(f"/schedules/{response.json()['id']}")
    assert detail.status_code == 200, detail.text
    return str(detail.json()["instances"][0]["transaction_id"])


def _match(client: TestClient, entry: str, bank: str) -> str:
    response = client.post("/matching/match", json={"expected_id": entry, "posted_id": bank})
    assert response.status_code < 300, response.text
    return str(response.json()["id"])


def test_waiting_manual_transaction_cannot_settle_another(admin_client: TestClient) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    first = _entry(admin_client, amount="-38.40")
    second = _entry(admin_client, amount="-40.00")
    result = admin_client.post("/matching/match", json={"expected_id": first, "posted_id": second})
    assert result.status_code == 422, result.text
    assert "waiting for its bank row" in result.json()["detail"]
    assert _view(admin_client, CHECKING, "unmatched").keys() == {first, second}
    assert _balance(admin_client, CHECKING) == Decimal("-78.40")


@pytest.mark.parametrize("already_matched", [False, True])
def test_sync_can_sweep_a_receipt_during_a_match_decision(
    harness: FeedHarness, monkeypatch: pytest.MonkeyPatch, already_matched: bool
) -> None:
    pending = {
        "id": "pending-receipt",
        "posted": _recent_epoch(20),
        "amount": "-38.40",
        "description": "Example merchant",
        "pending": True,
    }
    harness.use_payload(payload_of([pending], balance=None))
    connection_id = harness.connect()
    harness.map_new(connection_id, "Demo Checking", CHECKING)
    harness.sync(connection_id)
    (bank,) = _view(harness.client, CHECKING, "pending")
    entry = _entry(harness.client, amount="-38.40", category=UNCATEGORIZED)
    match_id = _match(harness.client, entry, bank) if already_matched else None

    sweeping = Event()
    deciding = Event()
    original_void = reconcile.void_pending
    original_lock = locks.lock_accounts

    def pause_sweep(session: Session, tx: Transaction, **kwargs: Any) -> bool:
        if tx.id == uuid.UUID(bank):
            sweeping.set()
            assert deciding.wait(6), "confirmation never attempted the account lock"
        return original_void(session, tx, **kwargs)

    def watch_account_lock(
        session: Session, account_ids: Iterable[uuid.UUID], *, skip_locked: bool = False
    ) -> list[Account]:
        if current_thread().name.startswith("confirm"):
            deciding.set()
        return original_lock(session, account_ids, skip_locked=skip_locked)

    def decide() -> None:
        assert sweeping.wait(6), "sync never reached the pending sweep"
        with _session() as session:
            session.execute(text("SET LOCAL statement_timeout = '6s'"))
            token = session.scalars(select(ApiToken).where(ApiToken.kind == "session")).first()
            assert token is not None
            if match_id is None:
                with pytest.raises(LedgerError, match="match is stale"):
                    matching.manual_match(
                        session,
                        expected_id=uuid.UUID(entry),
                        posted_id=uuid.UUID(bank),
                        token=token,
                    )
            else:
                with pytest.raises(matching.MatchDecided, match="it was undone since"):
                    matching.unmatch(session, match_id=uuid.UUID(match_id), token=token)

    monkeypatch.setattr(reconcile, "void_pending", pause_sweep)
    monkeypatch.setattr(locks, "lock_accounts", watch_account_lock)
    posted = {
        "id": "new-posted-receipt",
        "posted": _recent_epoch(10),
        "amount": "-9.10",
        "description": "Another merchant",
    }
    harness.use_payload(payload_of([posted], balance=None))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="confirm") as executor:
        confirmation = executor.submit(decide)
        harness.sync(connection_id)
        confirmation.result(timeout=9)
    assert _view(harness.client, CHECKING, "pending").keys() == {entry}
    assert _balance(harness.client, CHECKING) == Decimal("-47.50")


def test_due_hand_entry_counts_on_a_synced_account(
    admin_client: TestClient, migrated_engine: Engine
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _entry(admin_client, amount="-38.40")

    assert _balances(admin_client)[CHECKING] == Decimal("-38.40")
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    assert Decimal(_view(admin_client, CHECKING, "unmatched")[entry]["balance"]) == Decimal(
        "-38.40"
    )
    assert _category_totals()[UTILITIES] == Decimal("38.40")
    net = admin_client.get("/networth")
    assert net.status_code == 200, net.text
    assert Decimal(net.json()["net_worth"]) == Decimal("-38.40")
    with migrated_engine.connect() as connection:
        total = connection.scalar(
            text(
                "SELECT sum(total) FROM readmodel.v1_spending_by_category_month"
                " WHERE category_path = :category"
            ),
            {"category": UTILITIES},
        )
    assert total == Decimal("38.40")


def test_rollover_changes_balance_and_view_without_writing(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _entry(admin_client, amount="-38.40", days=3)

    assert _balances(admin_client)[CHECKING] == 0
    assert _view(admin_client, CHECKING, "upcoming")[entry]["balance"] is None
    assert UTILITIES not in _category_totals()

    pinned_clock.advance(timedelta(days=3))
    due_entries.run_job()

    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    assert entry not in _view(admin_client, CHECKING, "upcoming")
    assert entry in _view(admin_client, CHECKING, "unmatched")
    assert _category_totals()[UTILITIES] == Decimal("38.40")


def test_future_net_worth_cache_cannot_return_the_pre_entry_amount(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    _seed(admin_client)
    tomorrow = today() + timedelta(days=1)
    with _session() as session:
        networth.materialize_day(session, tomorrow)
        session.commit()
    _entry(admin_client, amount="-38.40", days=1)
    networth.consume_watermark()
    pinned_clock.advance(timedelta(days=1))
    due_entries.run_job()

    with _session() as session:
        row = networth.series(session, start=tomorrow, end=tomorrow)[0]
        assert Decimal(str(row["net_worth"])) == Decimal("-38.40")


@pytest.mark.parametrize("bank_amount", ["-38.40", "-44.00"])
def test_matching_swaps_the_entry_for_the_bank_row(
    admin_client: TestClient, bank_amount: str
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _entry(admin_client, amount="-38.40")
    before = _balance(admin_client, CHECKING)
    bank = _feed(amount=bank_amount)
    assert _balance(admin_client, CHECKING) == before + Decimal(bank_amount)
    assert entry in _view(admin_client, CHECKING, "unmatched")

    _match(admin_client, entry, bank)

    assert _balance(admin_client, CHECKING) == Decimal(bank_amount)
    assert _category_totals()[UTILITIES] == -Decimal(bank_amount)
    assert entry not in _view(admin_client, CHECKING, "unmatched")


@pytest.mark.parametrize(
    ("scheduled", "bank_amount", "bank_status", "bank_precategorized"),
    [
        (False, "-38.40", "posted", False),
        (False, "-38.40", "posted_auto", False),
        (False, "-38.40", "pending", False),
        (False, "-38.40", "pending", True),
        (False, "-38.40", "pending_then_posted", False),
        (False, "-38.40", "pending_then_posted", True),
        (True, "-42.40", "posted", False),
    ],
)
def test_waiting_category_split_survives_matching_and_undo(
    admin_client: TestClient,
    scheduled: bool,
    bank_amount: str,
    bank_status: str,
    bank_precategorized: bool,
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = (
        _schedule(
            admin_client,
            category=UTILITIES,
            payee="Example merchant",
            amount_match="within",
            within_amount="10.00",
        )
        if scheduled
        else _entry(admin_client, amount="-38.40")
    )
    lines = [
        {"category": UTILITIES, "amount": "-20.00", "memo": "Part of the bill"},
        {"category": DINING, "amount": "-18.40"},
    ]
    assert admin_client.get(f"/transactions/{entry}").json()["waiting_for_bank"] is True
    assert _view(admin_client, CHECKING, "pending")[entry]["waiting_for_bank"] is True
    post = admin_client.post(f"/transactions/{entry}/post")
    assert post.status_code == 422 and "waiting for its bank row" in post.json()["detail"]
    response = admin_client.put(f"/transactions/{entry}/split", json={"lines": lines})
    assert response.status_code == 200, response.text
    assert _category_totals() == {UTILITIES: Decimal("20.00"), DINING: Decimal("18.40")}
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    if not scheduled:
        assert _view(admin_client, CHECKING, "unmatched")[entry]["unmatched"] == "hand_entry"

    bank = _feed(amount=bank_amount, status=bank_status.split("_")[0], payee="Example merchant")
    previous_category = UNCATEGORIZED
    if bank_precategorized:
        previous_category = DINING
        chosen = admin_client.patch(f"/transactions/{bank}", json={"category": previous_category})
        assert chosen.status_code == 200, chosen.text
    if scheduled or bank_status == "posted_auto":
        decision = admin_client.post("/matching/run")
        assert decision.json()["auto_matched"] + decision.json()["rule_confirmed"] == 1, (
            decision.text
        )
        with _session() as session:
            match_id = session.execute(
                text("SELECT id FROM matches WHERE state = 'confirmed'")
            ).scalar_one()
    else:
        match_id = _match(admin_client, entry, bank)
    assert _balance(admin_client, CHECKING) == Decimal(bank_amount)
    settled_utility = -Decimal(bank_amount) - Decimal("18.40")
    matched_totals = (
        {previous_category: -Decimal(bank_amount)}
        if bank_precategorized
        else {UTILITIES: settled_utility, DINING: Decimal("18.40")}
    )
    assert _category_totals() == matched_totals
    detail = admin_client.get(f"/transactions/{bank}").json()
    assert detail["waiting_for_bank"] is False
    if bank_precategorized:
        assert detail["split"] is None and detail["category_path"] == previous_category
    else:
        assert {
            (line["target"], Decimal(line["amount"]), line["memo"])
            for line in detail["split"]["lines"]
        } == {(UTILITIES, -settled_utility, "Part of the bill"), (DINING, Decimal("-18.40"), None)}

    if bank_status == "pending_then_posted":
        posted = _feed(amount=bank_amount, payee="Example merchant")
        with _session() as session:
            pending = session.get_one(Transaction, uuid.UUID(bank))
            successor = session.get_one(Transaction, uuid.UUID(posted))
            reconcile.void_pending(session, pending, successor=successor)
            session.commit()
        bank = posted
        assert _balance(admin_client, CHECKING) == Decimal(bank_amount)
        assert _category_totals() == matched_totals

    undone = admin_client.post(f"/matching/{match_id}/unmatch")
    assert undone.status_code == 200, undone.text
    reopened = admin_client.get(f"/transactions/{entry}").json()
    assert reopened["waiting_for_bank"] is True
    assert {
        (line["target"], Decimal(line["amount"]), line["memo"])
        for line in reopened["split"]["lines"]
    } == {(UTILITIES, Decimal("-20.00"), "Part of the bill"), (DINING, Decimal("-18.40"), None)}
    bank_detail = admin_client.get(f"/transactions/{bank}").json()
    assert bank_detail["split"] is None and bank_detail["category_path"] == previous_category
    restored_totals = {UTILITIES: Decimal("20.00"), DINING: Decimal("18.40")}
    restored_totals[previous_category] = restored_totals.get(
        previous_category, Decimal(0)
    ) - Decimal(bank_amount)
    assert _category_totals() == restored_totals
    if bank_precategorized:
        bank_row = next(row for row in _register(admin_client) if row["id"] == bank_detail["id"])
        assert bank_row["category_source"] == "person"
    assert _balance(admin_client, CHECKING) == Decimal(bank_amount) - Decimal("38.40")


@pytest.mark.parametrize("posting", ["already_posted", "same_id", "new_id"])
def test_manual_split_keeps_the_category_chosen_on_the_bank_row(
    harness: FeedHarness, posting: str
) -> None:
    client = harness.client
    bank_row = {
        "id": "example-receipt",
        "posted": _recent_epoch(20),
        "amount": "-18.40",
        "description": "Example merchant",
        "pending": posting != "already_posted",
    }
    harness.use_payload(payload_of([bank_row], balance=None))
    connection_id = harness.connect()
    harness.map_new(connection_id, "Demo Checking", CHECKING)
    harness.sync(connection_id)
    (receipt,) = _view(client, CHECKING, "pending" if bank_row["pending"] else "posted")
    for name, path in [("Utilities", UTILITIES), ("Dining", DINING)]:
        category = client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert category.status_code == 201, category.text
    entry = _entry(client, amount="-38.40", payee="Example merchant")
    lines = [
        {"category": UTILITIES, "amount": "-20.00", "memo": "Part of the bill"},
        {"category": DINING, "amount": "-18.40"},
    ]
    split = client.put(f"/transactions/{entry}/split", json={"lines": lines})
    assert split.status_code == 200, split.text
    chosen = client.patch(f"/transactions/{receipt}", json={"category": UTILITIES})
    assert chosen.status_code == 200, chosen.text
    original_bank = next(row for row in _register(client) if row["id"] == receipt)
    assert _balance(client, CHECKING) == Decimal("-56.80")
    assert _category_totals() == {UTILITIES: Decimal("38.40"), DINING: Decimal("18.40")}

    match_id = _match(client, entry, receipt)
    matched = client.get(f"/transactions/{receipt}").json()
    assert matched["split"] is None and matched["category_path"] == UTILITIES
    assert _balance(client, CHECKING) == Decimal("-18.40")
    assert _category_totals() == {UTILITIES: Decimal("18.40")}

    if bank_row["pending"]:
        posted = {**bank_row, "pending": False}
        if posting == "new_id":
            posted["id"] = "example-posted-receipt"
        harness.use_payload(payload_of([posted], balance=None))
        assert harness.sync(connection_id)["voided_pendings"] == 1
        (receipt,) = _view(client, CHECKING, "posted")
    before_undo = client.get(f"/transactions/{receipt}").json()
    assert before_undo["split"] is None and before_undo["category_path"] == UTILITIES
    assert _balance(client, CHECKING) == Decimal("-18.40")
    assert _category_totals() == {UTILITIES: Decimal("18.40")}

    undone = client.post(f"/matching/{match_id}/unmatch")
    assert undone.status_code == 200, undone.text
    row = next(row for row in _register(client) if row["id"] == before_undo["id"])
    assert row["category_path"] == UTILITIES
    assert row["category_source"] == original_bank["category_source"]
    reopened = client.get(f"/transactions/{entry}").json()
    assert {
        (line["target"], Decimal(line["amount"]), line["memo"])
        for line in reopened["split"]["lines"]
    } == {(UTILITIES, Decimal("-20.00"), "Part of the bill"), (DINING, Decimal("-18.40"), None)}
    assert _balance(client, CHECKING) == Decimal("-56.80")
    assert _category_totals() == {UTILITIES: Decimal("38.40"), DINING: Decimal("18.40")}


def test_automatic_match_rechecks_amount_after_bank_correction(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _entry(admin_client, amount="-38.40", payee="Example merchant")
    split = admin_client.put(
        f"/transactions/{entry}/split",
        json={
            "lines": [
                {"category": UTILITIES, "amount": "-20.00"},
                {"category": DINING, "amount": "-18.40"},
            ]
        },
    )
    assert split.status_code == 200, split.text
    bank = _feed(amount="-38.40", payee="Example merchant")
    original_score = matching._best_for_entry

    def score_then_correct(*args: Any, **kwargs: Any) -> Any:
        scored = original_score(*args, **kwargs)
        assert scored is not None
        response = admin_client.patch(f"/transactions/{bank}", json={"amount": "-44.00"})
        assert response.status_code == 200, response.text
        return scored

    monkeypatch.setattr(matching, "_best_for_entry", score_then_correct)
    matched = admin_client.post("/matching/run")
    assert matched.status_code == 200, matched.text
    assert matched.json()["auto_matched"] == 0
    assert _view(admin_client, CHECKING, "unmatched").keys() == {entry}
    assert _balance(admin_client, CHECKING) == Decimal("-82.40")


def test_waiting_entry_delete_does_not_offer_restore(admin_client: TestClient) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _entry(admin_client, amount="-38.40")
    response = admin_client.post(f"/transactions/{entry}/void", json={"note": "Not this one"})
    assert response.status_code == 422
    response = admin_client.post(f"/transactions/{entry}/void")
    assert response.status_code == 200, response.text
    assert response.json()["void_id"] is None
    assert _balance(admin_client, CHECKING) == 0


def test_a_hand_entry_without_a_feed_can_still_split_and_post(admin_client: TestClient) -> None:
    _seed(admin_client)
    entry = _entry(admin_client, amount="-38.40")
    assert admin_client.get(f"/transactions/{entry}").json()["waiting_for_bank"] is False
    response = admin_client.put(
        f"/transactions/{entry}/split",
        json={
            "lines": [
                {"category": UTILITIES, "amount": "-20.00"},
                {"category": DINING, "amount": "-18.40"},
            ]
        },
    )
    assert response.status_code == 200, response.text
    assert admin_client.post(f"/transactions/{entry}/post").status_code == 200
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")


def test_entered_occurrence_is_voided_through_the_register(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    _seed(admin_client)
    entry = _schedule(admin_client, category=UTILITIES)
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    pinned_clock.advance(timedelta(days=1))
    due_entries.run_job()
    with _session() as session:
        forecast = schedules.forecast_account(session, account_ref=CHECKING, horizon_days=3)
    assert forecast["forecast"].start_balance == Decimal("-38.40")
    assert all(day.balance == Decimal("-38.40") for day in forecast["forecast"].days)
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")

    skip = admin_client.post(f"/expected/{entry}/skip")
    assert skip.status_code == 409, skip.text
    reset = admin_client.post(f"/transactions/{entry}/reset-instance")
    assert reset.status_code == 422, reset.text
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    void = admin_client.post(f"/transactions/{entry}/void")
    assert void.status_code == 200, void.text
    assert _balance(admin_client, CHECKING) == 0


def test_due_paycheck_contributes_to_balance(admin_client: TestClient) -> None:
    _seed(admin_client)
    income = admin_client.post(
        "/categories", json={"name": "Pay", "type": "category_income", "path": "income.pay"}
    )
    assert income.status_code == 201, income.text
    _schedule(admin_client, category="income.pay", amount="700.00", name="Example payroll")
    assert _balance(admin_client, CHECKING) == Decimal("700.00")


@pytest.mark.parametrize("target", [None, CARD])
def test_all_schedules_book_on_rollover(
    admin_client: TestClient, pinned_clock: PinnedClock, target: str | None
) -> None:
    _seed(admin_client)
    assert (
        admin_client.post(
            "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
        ).status_code
        == 201
    )
    _connect(CHECKING, CARD)
    future = today() + timedelta(days=1)
    occurrence = _schedule(
        admin_client,
        dtstart=future.isoformat(),
        counterparty_account=target,
        **({"category": UTILITIES} if target is None else {}),
    )
    assert _balance(admin_client, CHECKING) == 0
    pinned_clock.advance(timedelta(days=1))
    due_entries.run_job()
    assert admin_client.get(f"/transactions/{occurrence}").json()["status"] == "pending"
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    assert _balance(admin_client, CARD) == (Decimal("38.40") if target else 0)


def test_off_schedule_is_a_plan_until_entered(admin_client: TestClient) -> None:
    _seed(admin_client)
    entry = _schedule(admin_client, category=UTILITIES, autopost_policy="wait_for_match")
    assert entry in _view(admin_client, CHECKING, "upcoming")
    assert _balance(admin_client, CHECKING) == 0
    response = admin_client.post(f"/expected/{entry}/enter")
    assert response.status_code == 200, response.text
    assert response.json()["transaction_id"] == entry
    assert admin_client.get(f"/transactions/{entry}").json()["status"] == "pending"
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")


def _transfer_receipt(
    account: str,
    amount: str,
    *,
    status: str = "posted",
    description: str = "Example card payment",
    payee: str | None = None,
) -> str:
    from purser import crypto, ledger
    from purser.core.ledger import Origin, Status
    from purser.feed.importer import _uncategorized
    from purser.models import RawFetch

    with _session() as session:
        mapped = session.scalar(select(Account).where(Account.path == account))
        assert mapped is not None
        assert mapped.connection_id is not None
        if mapped.external_id is None:
            mapped.external_id = account
        fetch = RawFetch(
            connection_id=mapped.connection_id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt("{}"),
        )
        session.add(fetch)
        session.flush()
        row = ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=str(_uncategorized(session, income=Decimal(amount) > 0).id),
            amount=Decimal(amount),
            date=today(),
            payee_name=payee,
            description=description,
            requested_status=Status(status),
            origin=Origin.IMPORT,
            source_fetch_id=fetch.id,
            content_hash=uuid.uuid4().hex,
            token=None,
        )
        session.commit()
        return str(row.id)


@pytest.mark.parametrize("entry_path", ["rollover", "enter", "edit"])
def test_entry_leaves_the_live_transfer_proposal_untouched(
    admin_client: TestClient, pinned_clock: PinnedClock, entry_path: str
) -> None:
    client = admin_client
    occurrence = _card_occurrence(client, dtstart=(today() + timedelta(days=1)).isoformat())
    # Outside the schedule's tolerance, so a proposal: a fitting first row
    # would settle the occurrence on its own (decision 422).
    bank = _transfer_receipt(CHECKING, "-1250.00")
    with _session() as session:
        assert matching.run_matching(session)["proposed"] == 1
        proposal = session.scalars(select(Match)).one()
        before = (proposal.id, proposal.posted_id, proposal.review_reason, proposal.score)
        session.commit()

    if entry_path == "rollover":
        pinned_clock.advance(timedelta(days=1))
        due_entries.run_job()
    elif entry_path == "enter":
        result = client.post(f"/expected/{occurrence}/enter").raise_for_status()
        assert result.json()["status"] == "expected"
    else:
        client.post(
            f"/expected/{occurrence}/reschedule", json={"date": today().isoformat()}
        ).raise_for_status()

    with _session() as session:
        proposal = session.scalars(select(Match)).one()
        assert (proposal.id, proposal.posted_id, proposal.review_reason, proposal.score) == before
        assert (proposal.state, proposal.posted_id) == ("proposed", uuid.UUID(bank))
        planned = session.get_one(Transaction, uuid.UUID(occurrence))
        assert planned.status == "expected" and planned.entry_terms is None
        assert not session.scalar(
            select(AuditLog.id).where(
                AuditLog.entity_id == planned.id, AuditLog.action == "transaction.enter"
            )
        )
    assert _balance(client, CHECKING) == Decimal("-1250.00")
    assert _balance(client, CARD) == Decimal("0.00")


@pytest.mark.parametrize("run", ["job", "rest"])
@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_matching_decides_an_arrived_receipt_before_due_entry(
    admin_client: TestClient, pinned_clock: PinnedClock, run: str, mode: str
) -> None:
    client = admin_client
    _seed(client)
    _connect(CHECKING)
    tomorrow = (today() + timedelta(days=1)).isoformat()
    occurrence = _schedule(client, dtstart=tomorrow, category=UTILITIES, payee="City Power Co")
    without_receipt = _schedule(
        client, dtstart=tomorrow, category=UTILITIES, name="Example refund", amount="7.50"
    )
    pinned_clock.advance(timedelta(days=1))
    bank = _feed(amount="-38.40")
    client.put("/config", json={"auto_match": mode}).raise_for_status()

    if run == "job":
        matching.run_matching_job()
    else:
        client.post("/matching/run").raise_for_status()

    with _session() as session:
        match = session.scalars(select(Match)).one()
        assert (str(match.expected_id), str(match.posted_id)) == (occurrence, bank)
        assert match.state == ("confirmed" if mode == "when_certain" else "proposed")
        row = session.get_one(Transaction, uuid.UUID(occurrence))
        assert row.status == ("void" if mode == "when_certain" else "expected")
        assert row.entry_terms is None
        assert session.get_one(Transaction, uuid.UUID(without_receipt)).status == "pending"
    assert _balance(client, CHECKING) == Decimal("-30.90")


@pytest.mark.parametrize("busy", [False, True])
def test_promotion_after_matching_keeps_both_planned_transfer_legs(
    admin_client: TestClient, pinned_clock: PinnedClock, busy: bool
) -> None:
    client = admin_client
    _seed(client)
    client.post(
        "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
    ).raise_for_status()
    _connect(CHECKING)
    occurrence = _schedule(
        client,
        dtstart=(today() + timedelta(days=1)).isoformat(),
        counterparty_account=CARD,
        payee_match="equals",
        payee_match_texts=[{"text": "Example card payment"}],
    )
    pinned_clock.advance(timedelta(days=1))
    bank = _transfer_receipt(CHECKING, "-38.40")
    with _session() as holder:
        if busy:
            matching.lock_bank_line(holder, uuid.UUID(bank))
        client.post("/matching/run").raise_for_status()

    with _session() as session:
        planned = session.get_one(Transaction, uuid.UUID(occurrence))
        assert planned.status == "expected" and planned.entry_terms is None
        assert len(planned.postings) == 2
        match = session.scalar(select(Match))
        if busy:
            assert match is None
        else:
            assert match is not None and match.state == "proposed"
        schedule_id = planned.schedule_id
    if not busy:
        client.patch(f"/schedules/{schedule_id}", json={"amount_match": "any"}).raise_for_status()
        with _session() as session:
            assert session.get_one(Transaction, uuid.UUID(occurrence)).status == "expected"
            assert session.scalars(select(Match.state)).all() == ["proposed"]
    assert _balance(client, CHECKING) == Decimal("-38.40")
    assert _balance(client, CARD) == Decimal("0.00")


def _converted_transfer_proposal(
    client: TestClient, checking_status: str = "posted", *, card_synced: bool = True
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    _seed(client)
    client.post(
        "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
    ).raise_for_status()
    _connect(CHECKING)
    client.put("/config", json={"auto_match": "when_certain"}).raise_for_status()
    occurrence = _schedule(
        client,
        name="Example card remittance",
        counterparty_account=CARD,
        amount="-1200.00",
        amount_match="within",
        within_amount="150.00",
        match_days=3,
        payee_match="automatic",
        autopost_policy="wait_for_match",
    )
    evidence = {
        "state": "estimated",
        "source": "history",
        "as_of": today().isoformat(),
        "note": "Estimate from past payments",
    }
    client.patch(
        f"/schedules/instances/{occurrence}/certainty",
        json={"amount": evidence, "date": evidence},
    ).raise_for_status()

    # The paying bank's text does not name the card account (decision 422);
    # the amount and the date agree, so the row is suggested.
    checking_id = uuid.UUID(
        _transfer_receipt(
            CHECKING, "-1180.00", status=checking_status, description="Example crd payment"
        )
    )
    with _session() as session:
        assert matching.run_matching(session)["proposed"] == 1
        proposal = session.scalars(select(Match)).one()
        assert (proposal.expected_id, proposal.posted_id, proposal.review_reason) == (
            uuid.UUID(occurrence),
            checking_id,
            "payee",
        )
        proposal_id = proposal.id
        # The conversion used by categorization can still produce this shape
        # when the card's feed hasn't been connected yet.
        checking = session.get_one(Transaction, checking_id)
        transfer = transfers.convert_to_transfer(
            session, tx=checking, target_ref=CARD, token=None, auto_pairing=True
        )
        transfer_id = transfer.id
        assert (transfer_id == checking_id) == (checking_status == "pending")
        session.commit()

    if not card_synced:
        return uuid.UUID(occurrence), checking_id, transfer_id, proposal_id
    _connect(CARD)
    card_id = uuid.UUID(_transfer_receipt(CARD, "1180.00"))
    if checking_status == "pending":
        # Local Post makes the transfer eligible for auto-linking. The
        # checking bank's own posted observation supplies its clearing evidence.
        client.post(f"/transactions/{transfer_id}/post").raise_for_status()
        with _session() as session:
            checking = session.get_one(Transaction, checking_id)
            assert checking.source_fetch_id is not None
            account = session.scalars(select(Account).where(Account.path == CHECKING)).one()
            reconcile.record_bank_post(
                session, checking.id, account, checking.source_fetch_id, today()
            )
            session.commit()

    with _session() as session:
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 1
        card = session.get_one(Transaction, card_id)
        assert card.superseded_by == transfer_id
        transfer = session.get_one(Transaction, transfer_id)
        assert transfers.posted_backed_sides(session, transfer) == {
            p.account_id for p in transfer.postings
        }
        session.commit()
    return uuid.UUID(occurrence), checking_id, transfer_id, proposal_id


@pytest.mark.parametrize(
    ("checking_status", "card_synced"), [("pending", True), ("posted", True), ("posted", False)]
)
def test_estimated_transfer_proposal_settles_after_bank_rows_link(
    admin_client: TestClient, checking_status: str, card_synced: bool
) -> None:
    occurrence, _, transfer_id, proposal_id = _converted_transfer_proposal(
        admin_client, checking_status, card_synced=card_synced
    )
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 1
        settled = session.scalars(select(Match).where(Match.state == "confirmed")).one()
        assert settled.id == proposal_id
        assert (settled.expected_id, settled.posted_id, settled.auto_rule) == (
            occurrence,
            transfer_id,
            "within",
        )
        session.commit()
    assert _balance(admin_client, CHECKING) == Decimal("-1180.00")
    assert _balance(admin_client, CARD) == Decimal("1180.00")


@pytest.mark.parametrize("alternative", [False, True])
def test_retained_transfer_proposal_follows_the_correction_into_review(
    admin_client: TestClient, alternative: bool
) -> None:
    client = admin_client
    occurrence, _, transfer_id, proposal_id = _converted_transfer_proposal(client)
    client.put("/config", json={"auto_match": "recommend"}).raise_for_status()
    if alternative:
        client.post(
            "/matching/confirm-transfer",
            json={
                "outgoing_id": _transfer_receipt(CHECKING, "-1200.00"),
                "incoming_id": _transfer_receipt(CARD, "1200.00"),
            },
        ).raise_for_status()
    posted_total = Decimal("2380.00" if alternative else "1180.00")
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 0
        current = session.get_one(Match, proposal_id)
        assert (current.expected_id, current.posted_id, current.state, current.variance) == (
            occurrence,
            transfer_id,
            "proposed",
            Decimal("20.00"),
        )
        assert current.review_reason == ("ambiguous" if alternative else "recommend")
        for account, amount in ((CHECKING, -posted_total), (CARD, posted_total)):
            forecast = schedules.forecast_account(session, account_ref=account, horizon_days=2)
            assert all(day.balance == amount for day in forecast["forecast"].days)
        session.commit()
    (card,) = client.get("/suggestions", params={"kind": "match", "status": "open"}).json()
    assert live_revision_id(card["draft"]["posted_id"]) == str(transfer_id)
    client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"}).raise_for_status()
    with _session() as session:
        assert session.get_one(Match, proposal_id).state == "confirmed"


def test_rejection_of_original_proposal_covers_the_transfer_correction(
    admin_client: TestClient,
) -> None:
    client = admin_client
    _, _, _, proposal_id = _converted_transfer_proposal(client)
    client.post(f"/matching/{proposal_id}/reject").raise_for_status()
    for mode in ("recommend", "when_certain"):
        client.put("/config", json={"auto_match": mode}).raise_for_status()
        with _session() as session:
            matching.run_matching(session)
            assert session.scalars(select(Match.state)).all() == ["rejected"]


def test_returned_transfer_proposal_follows_the_correction_without_settling(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    client = admin_client
    occurrence, original_id, transfer_id, _ = _converted_transfer_proposal(client)
    with _session() as session:
        proposal = session.scalars(select(Match)).one()
        assert proposal.posted_id == original_id
        # Reuse the returned proposal state that the review action produces.
        proposal.review_reason = "returned"
        session.commit()
    pinned_clock.advance(timedelta(days=1))
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 0
        returned = session.scalars(select(Match)).one()
        assert (
            returned.expected_id,
            returned.posted_id,
            returned.review_reason,
            returned.state,
        ) == (
            occurrence,
            transfer_id,
            "returned",
            "proposed",
        )


@pytest.mark.parametrize("via_card", [False, True])
def test_confirmation_of_old_proposal_cannot_race_its_transfer_retarget(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
    monkeypatch: pytest.MonkeyPatch,
    via_card: bool,
) -> None:
    client = admin_client
    _, _, transfer_id, proposal_id = _converted_transfer_proposal(client)
    client.put("/config", json={"auto_match": "recommend"}).raise_for_status()
    url, body = f"/matching/{proposal_id}/confirm", None
    if via_card:
        pinned_clock.advance(suggestions.held_card_wait() + timedelta(days=1))
        with _session() as session:
            proposal = session.get_one(Match, proposal_id)
            card = suggestions.upsert_match_suggestion(session, proposal)
            assert card is not None
            url, body = f"/suggestions/{card.id}/decide", {"decision": "accept"}
            session.commit()

    execute = matching._execute_match

    def retarget_before_lock(session: Session, **kwargs: Any) -> Match:
        with _session() as other:
            matching.run_matching(other)
            other.commit()
        return execute(session, **kwargs)

    monkeypatch.setattr(matching, "_execute_match", retarget_before_lock)
    stale = client.post(url, json=body)
    assert stale.status_code == 422, stale.text
    assert "proposed bank row changed" in stale.json()["detail"]
    with _session() as session:
        proposal = session.get_one(Match, proposal_id)
        assert (proposal.posted_id, proposal.state) == (transfer_id, "proposed")


def test_corrected_transfer_still_needs_both_synced_receipts_under_lock(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    occurrence, _, transfer_id, proposal_id = _converted_transfer_proposal(admin_client)
    lock = matching._lock_open_expected
    unlinked = False

    def unlink_before_match(session: Session, expected: Transaction) -> Transaction:
        nonlocal unlinked
        if not unlinked and expected.id == occurrence:
            with _session() as other:
                assert not transfers.unlink_transfer(other, transfer_id=transfer_id, token=None)[
                    "transfer_voided"
                ]
                other.commit()
            unlinked = True
        return lock(session, expected)

    monkeypatch.setattr(matching, "_lock_open_expected", unlink_before_match)
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 0
        assert unlinked
        assert session.get_one(Match, proposal_id).state == "proposed"


def test_confirmation_waits_for_a_second_correction_of_a_retargeted_proposal(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin_client
    occurrence, original_id, transfer_id, proposal_id = _converted_transfer_proposal(
        client, card_synced=False
    )
    client.put("/config", json={"auto_match": "recommend"}).raise_for_status()
    with _session() as session:
        matching.run_matching(session)
        assert session.get_one(Match, proposal_id).posted_id == transfer_id
        session.commit()
    client.put("/config", json={"auto_match": "when_certain"}).raise_for_status()

    lock = matching._lock_open_expected
    corrected = False

    def correct_before_match(session: Session, expected: Transaction) -> Transaction:
        nonlocal corrected
        if not corrected and expected.id == occurrence:
            body = {"account": CHECKING, "amount": "-1150.00"}
            change = preview(client, str(original_id), body)
            assert change["remove_matches"] == []
            apply(client, str(original_id), body, change).raise_for_status()
            corrected = True
        return lock(session, expected)

    monkeypatch.setattr(matching, "_lock_open_expected", correct_before_match)
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 0
        assert corrected
        assert session.get_one(Match, proposal_id).state == "proposed"
        session.commit()
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 1
        settled = session.get_one(Match, proposal_id)
        assert settled.posted_id == lineage.current_rows(session, [transfer_id])[transfer_id]
        assert abs(settled.variance) == Decimal("50.00")


def test_confirmation_waits_when_a_scored_bank_row_becomes_a_transfer(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin_client
    _seed(client)
    client.post(
        "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
    ).raise_for_status()
    _connect(CHECKING)
    occurrence = uuid.UUID(
        _schedule(
            client,
            counterparty_account=CARD,
            amount="-1200.00",
            amount_match="any",
            payee_match="equals",
            payee_match_texts=[{"text": "Example card payment"}],
            autopost_policy="wait_for_match",
        )
    )
    bank_id = uuid.UUID(_transfer_receipt(CHECKING, "-1180.00"))
    client.put("/config", json={"auto_match": "recommend"}).raise_for_status()
    with _session() as session:
        assert matching.run_matching(session)["proposed"] == 1
        proposal_id = session.scalars(select(Match.id)).one()
        session.commit()
    client.put("/config", json={"auto_match": "when_certain"}).raise_for_status()

    lock = matching._lock_open_expected
    corrected = False

    def correct_before_match(session: Session, expected: Transaction) -> Transaction:
        nonlocal corrected
        if not corrected and expected.id == occurrence:
            body = {"account": CHECKING, "amount": "-1150.00", "category": f"[{CARD}]"}
            change = preview(client, str(bank_id), body)
            assert change["remove_matches"] == []
            apply(client, str(bank_id), body, change).raise_for_status()
            corrected = True
        return lock(session, expected)

    monkeypatch.setattr(matching, "_lock_open_expected", correct_before_match)
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 0
        assert corrected
        assert session.get_one(Match, proposal_id).state == "proposed"
        session.commit()
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 1
        settled = session.get_one(Match, proposal_id)
        assert settled.posted_id == lineage.current_rows(session, [bank_id])[bank_id]
        assert abs(settled.variance) == Decimal("50.00")


@pytest.mark.parametrize("field", ["date", "amount"])
def test_confirmation_waits_when_an_occurrence_is_edited_after_scoring(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    client = admin_client
    occurrence, _, transfer_id, proposal_id = _converted_transfer_proposal(
        client, card_synced=False
    )
    lock = matching._lock_open_expected
    edited = False
    later = (today() + timedelta(days=14)).isoformat()

    def edit_before_match(session: Session, expected: Transaction) -> Transaction:
        nonlocal edited
        if not edited and expected.id == occurrence:
            if field == "date":
                client.post(
                    f"/expected/{occurrence}/reschedule", json={"date": later}
                ).raise_for_status()
            else:
                client.patch(
                    f"/transactions/{occurrence}", json={"account": CHECKING, "amount": "-1300.00"}
                ).raise_for_status()
            edited = True
        return lock(session, expected)

    monkeypatch.setattr(matching, "_lock_open_expected", edit_before_match)
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == 0
        assert edited
        assert session.get_one(Transaction, occurrence).status == "expected"
        assert session.get_one(Match, proposal_id).state == "proposed"
        session.commit()
    with _session() as session:
        assert matching.run_matching(session)["rule_confirmed"] == (1 if field == "amount" else 0)
        match = session.get_one(Match, proposal_id)
        if field == "amount":
            assert match.posted_id == transfer_id
            assert (match.state, abs(match.variance)) == ("confirmed", Decimal("120.00"))
        else:
            # Two weeks from its bank row, the occurrence has no use for the
            # card: it is withdrawn, not rejected.
            assert (match.state, match.decided_by) == ("rejected", None)
            card = session.scalars(select(Suggestion).where(Suggestion.kind == "match")).one()
            assert card.status == "withdrawn"
            assert session.get_one(Transaction, occurrence).date.isoformat() == later


@pytest.mark.parametrize(
    ("first", "actual", "card_fed"),
    [
        (CARD, "1200.00", True),
        (CHECKING, "1200.00", True),
        (CARD, "1180.00", True),
        (CHECKING, "1200.00", False),
    ],
)
def test_entered_transfer_clears_each_bank_side(
    admin_client: TestClient, first: str, actual: str, card_fed: bool
) -> None:
    _seed(admin_client)
    card = admin_client.post(
        "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
    )
    assert card.status_code == 201, card.text
    _connect(CHECKING)
    if card_fed:
        _connect(CARD)
    with _session() as session:
        for account in session.scalars(select(Account).where(Account.path.in_((CHECKING, CARD)))):
            if account.connection_id is not None:
                account.external_id = account.path
        session.commit()
    dates = [(today() - timedelta(days=days)).strftime("%m/%d/%Y") for days in (60, 2)]
    qif = admin_client.post(
        "/import/qif",
        json={
            "content": "!Account\nNExample Checking\nTBank\n^\n!Type:Bank\n"
            + "".join(
                f"D{date}\nT{amount}\nPExample file history\n^\n"
                for date, amount in zip(dates, ("-15.00", "-2.00"), strict=True)
            ),
            "account_map": {"Example Checking": CHECKING},
        },
    )
    assert qif.status_code == 200, qif.text
    history = {row["id"] for row in _register(admin_client)}
    tx_id = _schedule(
        admin_client,
        name="Example card payment",
        counterparty_account=CARD,
        amount="-1200.00",
        amount_match="within",
        within_amount="25.00",
    )
    assert _balance(admin_client, CHECKING) == Decimal("-1217.00")
    assert _balance(admin_client, CARD) == Decimal("1200.00")
    post = admin_client.post(f"/transactions/{tx_id}/post")
    assert post.status_code == 422, post.text

    cleared: set[str] = set()
    for account in (first, CHECKING if first == CARD else CARD):
        if account == CARD and not card_fed:
            continue
        _transfer_receipt(account, f"-{actual}" if account == CHECKING else actual)
        with _session() as session:
            assert transfers.auto_link_pass(session)["transfers_absorbed"] == 1
            session.commit()
        cleared.add(account)
        assert _balance(admin_client, CHECKING) == -Decimal(actual) - Decimal("17.00")
        assert _balance(admin_client, CARD) == Decimal(actual)
        for side in (CHECKING, CARD):
            row = next(row for row in _register(admin_client, side) if row["id"] == tx_id)
            if side in cleared:
                assert row["clearing_status"] == "cleared"
            elif side == CHECKING or card_fed:
                assert row["clearing_status"] == "not_cleared"
    assert history <= {row["id"] for row in _register(admin_client)}

    unlink = admin_client.post(f"/transactions/{tx_id}/unlink-transfer")
    assert unlink.status_code == 200, unlink.text
    assert _balance(admin_client, CHECKING) == -Decimal(actual) * 2 - Decimal("17.00")
    assert _balance(admin_client, CARD) == Decimal(actual) * (2 if card_fed else 1)
    with _session() as session:
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
    void = admin_client.post(
        f"/transactions/{tx_id}/void",
        json={"note": "Example transfer did not happen"},
    )
    assert void.status_code == 200, void.text
    assert _balance(admin_client, CHECKING) == -Decimal(actual) - Decimal("17.00")
    assert _balance(admin_client, CARD) == (Decimal(actual) if card_fed else 0)


def test_switch_off_allows_matching_the_plan_before_entry(admin_client: TestClient) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _schedule(admin_client, category=UTILITIES, autopost_policy="wait_for_match")
    bank = _feed(amount="-38.40")
    _match(admin_client, entry, bank)
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    assert admin_client.post(f"/expected/{entry}/enter").status_code == 422


def _card_occurrence(client: TestClient, **overrides: Any) -> str:
    _seed(client)
    assert (
        client.post(
            "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
        ).status_code
        == 201
    )
    _connect(CHECKING)
    _connect(CARD)
    return _schedule(
        client,
        name="Example card payment",
        counterparty_account=CARD,
        amount="-1200.00",
        amount_match="within",
        within_amount="25.00",
        **overrides,
    )


@pytest.mark.parametrize("enter_first", [True, False])
def test_stale_confirmation_respects_the_first_commit(
    admin_client: TestClient, enter_first: bool
) -> None:
    client = admin_client
    entry = _card_occurrence(client, autopost_policy="wait_for_match")
    pair = {
        "outgoing_id": _transfer_receipt(CHECKING, "-1180.00"),
        "incoming_id": _transfer_receipt(CARD, "1180.00"),
    }
    if enter_first:
        entered = client.post(f"/expected/{entry}/enter")
        assert entered.status_code == 200, entered.text
        # The pair is the entered transfer's two sides: confirming it joins
        # both rows to that transfer (decision 404), as the pass would.
        confirmed = client.post("/matching/confirm-transfer", json=pair)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["merged_transaction_id"] == entry
        with _session() as session:
            assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
            session.commit()
    else:
        confirmed = client.post("/matching/confirm-transfer", json=pair)
        assert confirmed.status_code == 200, confirmed.text
        entered = client.post(f"/expected/{entry}/enter")
        assert entered.status_code == 422, entered.text
    assert _balance(client, CHECKING) == Decimal("-1180.00")
    assert _balance(client, CARD) == Decimal("1180.00")


def test_enter_a_future_bill_counts_it_once_in_forecast(admin_client: TestClient) -> None:
    client = admin_client
    _seed(client)
    entry = _schedule(client, category=UTILITIES, dtstart=(today() + timedelta(days=1)).isoformat())
    response = client.post(f"/expected/{entry}/enter")
    assert response.status_code == 200, response.text
    with _session() as session:
        forecast = schedules.forecast_account(session, account_ref=CHECKING, horizon_days=3)[
            "forecast"
        ]
    assert forecast.start_balance == Decimal("-38.40")
    assert all(day.balance == Decimal("-38.40") for day in forecast.days)


def _map_checking_and_card(
    harness: FeedHarness, *, checking_balance: str | None = None
) -> tuple[str, str]:
    harness.use_payload(
        multi_payload_of(
            [
                account_of([], balance=checking_balance),
                account_of([], account_id="Example Card", balance=None),
            ]
        )
    )
    connection = harness.connect()
    checking_id = harness.map_new(connection, "Demo Checking", CHECKING)["account_id"]
    card = harness.client.post(
        f"/connections/{connection}/map",
        json={
            "external_id": "Example Card",
            "create": {"name": "Example Card", "type": "credit_card", "path": CARD},
        },
    )
    assert card.status_code == 200, card.text
    return connection, checking_id


def test_sync_settles_the_plan_before_its_background_matcher(
    harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = harness.client
    connection, _ = _map_checking_and_card(harness)
    entry = _schedule(
        client,
        name="Example Card payment",
        autopost_policy="wait_for_match",
        counterparty_account=CARD,
        amount="-1200.00",
        amount_match="within",
        within_amount="25.00",
    )
    sent = {
        "id": "bank-checking",
        "posted": _recent_epoch(0),
        "amount": "-1180.00",
        "description": "Transfer to Example Card",
    }
    received = {
        "id": "bank-card",
        "posted": _recent_epoch(0),
        "amount": "1180.00",
        "description": "Payment from Demo Checking",
    }
    harness.use_payload(
        multi_payload_of(
            [
                account_of([sent], balance=None),
                account_of([received], account_id="Example Card", balance=None),
            ]
        )
    )

    attempts = []
    matcher = matching.run_matching_job

    def try_enter_then_match() -> None:
        attempts.append(client.post(f"/expected/{entry}/enter").status_code)
        matcher()

    monkeypatch.setattr(matching, "run_matching_job", try_enter_then_match)
    harness.sync(connection)
    assert attempts == [422]
    (payment,) = _register(client, CHECKING)
    assert payment["status"] == "posted" and payment["is_transfer"]
    assert _balance(client, CHECKING) == Decimal("-1180.00")
    assert _balance(client, CARD) == Decimal("1180.00")


def test_sync_carries_a_confirmed_match_without_settling_a_second_plan(
    harness: FeedHarness,
) -> None:
    client = harness.client
    connection, _ = _map_checking_and_card(harness)
    first = _schedule(
        client,
        name="Regular card payment",
        autopost_policy="wait_for_match",
        counterparty_account=CARD,
        amount="-1200.00",
    )
    sent = {
        "id": "bank-checking",
        "posted": _recent_epoch(0),
        "amount": "-1200.00",
        "description": "Transfer to Example Card",
    }
    received = {
        "id": "bank-card",
        "posted": _recent_epoch(0),
        "amount": "1200.00",
        "description": "Payment from Demo Checking",
    }

    def use_bank_rows(card_rows: list[dict[str, Any]]) -> None:
        harness.use_payload(
            multi_payload_of(
                [
                    account_of([sent], balance=None),
                    account_of(card_rows, account_id="Example Card", balance=None),
                ]
            )
        )

    use_bank_rows([])
    harness.sync(connection)
    (bank_debit,) = _register(client, CHECKING)
    # The debit names the card and fits the only schedule: it settles it on
    # its own, held for the card's row (decision 422).
    with _session() as session:
        (only,) = session.scalars(select(Match).where(Match.expected_id == uuid.UUID(first)))
        assert (only.state, only.posted_id) == ("confirmed", uuid.UUID(bank_debit["id"]))
        first_match = str(only.id)
    second = _schedule(
        client,
        name="Additional card payment",
        autopost_policy="wait_for_match",
        counterparty_account=CARD,
        amount="-1200.00",
    )

    use_bank_rows([received])
    harness.sync(connection)
    (payment,) = _register(client, CHECKING)
    assert payment["status"] == "posted" and payment["is_transfer"]
    assert _balance(client, CHECKING) == Decimal("-1200.00")
    assert _balance(client, CARD) == Decimal("1200.00")
    with _session() as session:
        match = session.get_one(Match, uuid.UUID(first_match))
        assert match.state == "confirmed"
        assert match.posted_id != uuid.UUID(bank_debit["id"])
        assert session.get_one(Transaction, match.posted_id).stable_id == uuid.UUID(payment["id"])
        assert due_entries.is_plan(session.get_one(Transaction, uuid.UUID(second)))


def test_restore_after_anchoring_the_bank_keeps_the_local_transfer(harness: FeedHarness) -> None:
    client = harness.client
    connection, checking = _map_checking_and_card(harness, checking_balance="2000.00")
    harness.sync(connection)
    entry = _schedule(
        client, name="Example card payment", counterparty_account=CARD, amount="-1200.00"
    )
    _transfer_receipt(CARD, "1200.00")
    with _session() as session:
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 1
        session.commit()
    unlinked = client.post(f"/transactions/{entry}/unlink-transfer")
    assert unlinked.status_code == 200, unlinked.text
    voided = client.post(f"/transactions/{entry}/void", json={"note": "Example transfer"})
    assert voided.status_code == 200, voided.text
    anchor = client.post(f"/accounts/{checking}/starting-balance", json={})
    assert anchor.status_code == 200, anchor.text
    assert _balance(client, CHECKING) == Decimal("2000.00")

    revision = voided.json()["voided_id"]
    restored = client.post(f"/transactions/{revision}/restore")
    assert restored.status_code == 200, restored.text
    assert _balance(client, CHECKING) == Decimal("800.00")
    assert _balance(client, CARD) == Decimal("2400.00")


def test_unlink_first_pending_receipt_preserves_adopted_amount(admin_client: TestClient) -> None:
    client = admin_client
    entry = _card_occurrence(client)
    pending = _transfer_receipt(CARD, "1180.00", status="pending")
    joined = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": entry, "incoming_id": pending}
    )
    assert joined.status_code == 200, joined.text
    unlinked = client.post(f"/transactions/{entry}/unlink-transfer")
    assert unlinked.status_code == 200, unlinked.text
    assert _balance(client, CHECKING) == Decimal("-1180.00")
    _transfer_receipt(CHECKING, "-1170.00")
    with _session() as session:
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
        session.commit()
    assert _view(client, CHECKING, "unmatched")[entry]["amount"] == "-1180.0000"
    assert _balance(client, CHECKING) == Decimal("-2350.00")


def test_equal_amount_with_unrelated_payee_stays_separate(admin_client: TestClient) -> None:
    from purser import ledger

    client = admin_client
    _card_occurrence(client)
    bank = _transfer_receipt(CHECKING, "-1200.00")
    with _session() as session:
        token = session.scalar(select(ApiToken).where(ApiToken.kind == "session").limit(1))
        assert token is not None
        ledger.update_transaction(
            session, tx_id=uuid.UUID(bank), token=token, description="Annual insurance premium"
        )
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
        session.commit()
    assert _balance(client, CHECKING) == Decimal("-2400.00")


@pytest.mark.parametrize("policy", ["auto_post", "wait_for_match"])
@pytest.mark.parametrize("route", ["reschedule", "override", "certainty"])
def test_move_a_planned_occurrence_to_its_due_day(
    admin_client: TestClient, policy: str, route: str
) -> None:
    client = admin_client
    _seed(client)
    entry = _schedule(
        client,
        category=UTILITIES,
        dtstart=(today() + timedelta(days=1)).isoformat(),
        autopost_policy=policy,
    )
    fields = {"date": today().isoformat()}
    if route == "reschedule":
        response = client.post(f"/expected/{entry}/reschedule", json=fields)
    elif route == "override":
        response = client.patch(f"/transactions/{entry}", json=fields)
    else:
        response = client.patch(
            f"/schedules/instances/{entry}/certainty",
            json={
                "date": {
                    "value": fields["date"],
                    "state": "confirmed",
                    "source": "invoice",
                    "as_of": today().isoformat(),
                    "note": "Synthetic invoice due date",
                }
            },
        )
    assert response.status_code == 200, response.text
    automatic = policy == "auto_post"
    assert client.get(f"/transactions/{entry}").json()["status"] == (
        "pending" if automatic else "expected"
    )
    assert _balance(client, CHECKING) == (Decimal("-38.40") if automatic else 0)


def test_batch_materialization_can_overlap_due_preflight(
    admin_client: TestClient, pinned_clock: PinnedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = admin_client
    _seed(client)
    savings = "assets.example_savings"
    assert (
        client.post(
            "/accounts", json={"name": "Example Savings", "type": "savings", "path": savings}
        ).status_code
        == 201
    )
    tomorrow = (today() + timedelta(days=1)).isoformat()
    _schedule(client, category=UTILITIES, dtstart=tomorrow)
    _schedule(client, account=savings, category=UTILITIES, dtstart=tomorrow)
    pinned_clock.advance(timedelta(days=1))

    first_materialized, at_watermark = Event(), Event()
    materialize_schedule, dirty = schedules.materialize_schedule, due_entries._dirty

    def pause_materialize(*args: Any, **kwargs: Any) -> int:
        count = materialize_schedule(*args, **kwargs)
        if not first_materialized.is_set():
            first_materialized.set()
            assert at_watermark.wait(8)
        return count

    def observe_watermark(session: Session, first: date) -> None:
        if current_thread().name.startswith("preflight"):
            at_watermark.set()
        dirty(session, first)

    def materialize() -> None:
        with _session() as session:
            session.execute(text("SET LOCAL statement_timeout = '8s'"))
            schedules.materialize_all(session)
            session.commit()

    def preflight() -> None:
        assert first_materialized.wait(8)
        with _session() as session:
            session.execute(text("SET LOCAL statement_timeout = '8s'"))
            due_entries.promote(session, today=today())
            session.commit()

    monkeypatch.setattr(schedules, "materialize_schedule", pause_materialize)
    monkeypatch.setattr(due_entries, "_dirty", observe_watermark)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="materialize") as batch,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="preflight") as sync,
    ):
        jobs = (batch.submit(materialize), sync.submit(preflight))
        for job in jobs:
            job.result(timeout=12)
    assert _balance(client, CHECKING) == _balance(client, savings) == Decimal("-38.40")


@settings(
    max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(first_is_card=st.booleans(), cents=st.integers(-2400, 2400))
def test_entered_transfer_stays_balanced_and_once_posted_keeps_its_postings(
    client: TestClient, migrated_engine: Engine, first_is_card: bool, cents: int
) -> None:
    from tests.conftest import ADMIN_SETUP, reset_db

    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    entry = uuid.UUID(_card_occurrence(client))
    actual = Decimal("1200.00") + Decimal(cents).scaleb(-2)
    accounts = (CARD, CHECKING) if first_is_card else (CHECKING, CARD)
    posted: dict[uuid.UUID, Decimal] = {}
    for account in accounts:
        _transfer_receipt(account, str(actual if account == CARD else -actual))
        with _session() as session:
            result = transfers.auto_link_pass(session)
            assert result["transfers_absorbed"] == 1
            row = session.get_one(Transaction, entry)
            assert row.status == "posted"
            legs = {leg.id: Decimal(leg.amount) for leg in row.postings}
            assert sorted(legs.values()) == [-actual, actual]
            assert not posted or legs == posted
            posted = legs
            assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
            session.commit()
        assert _balance(client, CHECKING) == -actual
        assert _balance(client, CARD) == actual


def test_one_fetch_can_clear_both_sides_at_the_amount_of_the_first_fit(
    admin_client: TestClient,
) -> None:
    _seed(admin_client)
    card = admin_client.post(
        "/accounts", json={"name": "Example Card", "type": "credit_card", "path": CARD}
    )
    assert card.status_code == 201, card.text
    _connect(CHECKING, CARD)
    tx_id = _schedule(
        admin_client,
        counterparty_account=CARD,
        amount="-1200.00",
        amount_match="within",
        within_amount="25.00",
        payee_match="contains",
        payee_match_texts=[{"text": "card payment"}],
    )
    _transfer_receipt(CARD, "1180.00")
    # The other bank describes the same payment differently.
    checking = _transfer_receipt(CHECKING, "-1180.00")
    with _session() as session:
        bank = session.get_one(Transaction, uuid.UUID(checking))
        session.execute(text("SET LOCAL statement_timeout = '5s'"))
        from purser import ledger

        token = session.scalar(select(ApiToken).where(ApiToken.kind == "session").limit(1))
        assert token is not None
        ledger.update_transaction(
            session, tx_id=bank.id, token=token, description="Example ACH debit"
        )
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 2
        assert transfers.auto_link_pass(session)["transfers_absorbed"] == 0
        session.commit()
    assert _balance(admin_client, CHECKING) == Decimal("-1180.00")
    assert _balance(admin_client, CARD) == Decimal("1180.00")
    assert all(
        next(row for row in _register(admin_client, account) if row["id"] == tx_id)[
            "clearing_status"
        ]
        == "cleared"
        for account in (CHECKING, CARD)
    )


def test_sync_unlink_and_edit_serialize_on_an_entered_transfer(
    harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser import ledger

    client = harness.client
    harness.use_payload(
        multi_payload_of(
            [
                account_of([], balance=None),
                account_of([], account_id="Example Card", balance=None),
            ]
        )
    )
    connection = harness.connect()
    harness.map_new(connection, "Demo Checking", CHECKING)
    mapped = client.post(
        f"/connections/{connection}/map",
        json={
            "external_id": "Example Card",
            "create": {"name": "Example Card", "type": "credit_card", "path": CARD},
        },
    )
    assert mapped.status_code == 200, mapped.text
    tx_id = _schedule(
        client, name="Example card payment", counterparty_account=CARD, amount="-1200.00"
    )
    receipt = _transfer_receipt(CARD, "1200.00", status="pending")
    joined = client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": tx_id, "incoming_id": receipt},
    )
    assert joined.status_code == 200, joined.text
    invalid_void = client.post(f"/transactions/{tx_id}/void")
    assert invalid_void.status_code == 422, invalid_void.text
    harness.use_payload(
        multi_payload_of(
            [
                account_of([], balance=None),
                account_of(
                    [
                        {
                            "id": "posted-card-receipt",
                            "posted": _recent_epoch(0),
                            "amount": "1200.00",
                            "description": "Example card payment",
                        }
                    ],
                    account_id="Example Card",
                    balance=None,
                ),
            ]
        )
    )
    reconciling, edit_started = Event(), Event()
    void_pending = reconcile.void_pending

    def pause_reconcile(session: Session, tx: Transaction, **kwargs: Any) -> bool:
        if tx.id == uuid.UUID(receipt):
            reconciling.set()
            assert edit_started.wait(8)
        return void_pending(session, tx, **kwargs)

    def mutate() -> None:
        assert reconciling.wait(8), "sync did not inspect the linked pending receipt"
        with _session() as session:
            session.execute(text("SET LOCAL statement_timeout = '8s'"))
            token = session.scalar(select(ApiToken).where(ApiToken.kind == "session").limit(1))
            assert token is not None
            edit_started.set()
            transfers.unlink_transfer(session, transfer_id=uuid.UUID(tx_id), token=token)
            ledger.update_transaction(
                session, tx_id=uuid.UUID(tx_id), token=token, description="Example edited transfer"
            )
            session.commit()

    monkeypatch.setattr(reconcile, "void_pending", pause_reconcile)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sync = pool.submit(harness.sync, connection)
        change = pool.submit(mutate)
        sync.result(timeout=14)
        change.result(timeout=14)
    assert _balance(client, CHECKING) == Decimal("-1200.00")
    assert _balance(client, CARD) == Decimal("2400.00")


def test_first_posted_receipt_serializes_with_edit_across_connections(
    harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser import ledger

    client = harness.client
    _seed(client)
    _connect(CHECKING)
    harness.use_payload(payload_of([], account_id="Example Card", balance=None))
    connection = harness.connect()
    mapped = client.post(
        f"/connections/{connection}/map",
        json={
            "external_id": "Example Card",
            "create": {"name": "Example Card", "type": "credit_card", "path": CARD},
        },
    )
    assert mapped.status_code == 200, mapped.text
    entry = _schedule(
        client,
        name="Example card payment",
        counterparty_account=CARD,
        amount="-1200.00",
        amount_match="within",
        within_amount="25.00",
    )
    harness.use_payload(
        payload_of(
            [
                {
                    "id": "card-payment",
                    "posted": _recent_epoch(0),
                    "amount": "1180.00",
                    "description": "Example card payment",
                }
            ],
            account_id="Example Card",
            balance=None,
        )
    )

    receipt_locked, editing = Event(), Event()
    lock_accounts = transfers.lock_transfer_accounts

    def pause_after_lock(session: Session, rows: Iterable[Transaction], **kwargs: Any) -> None:
        rows = tuple(rows)
        lock_accounts(session, rows, **kwargs)
        if kwargs.get("skip_locked") and any(str(row.id) == entry for row in rows):
            receipt_locked.set()
            assert editing.wait(8)

    def change_description() -> None:
        assert receipt_locked.wait(8)
        with _session() as session:
            session.execute(text("SET LOCAL statement_timeout = '8s'"))
            token = session.scalar(select(ApiToken).where(ApiToken.kind == "session").limit(1))
            assert token is not None
            editing.set()
            ledger.update_transaction(
                session,
                tx_id=uuid.UUID(entry),
                token=token,
                description="Example card payment label",
            )
            session.commit()

    monkeypatch.setattr(transfers, "lock_transfer_accounts", pause_after_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sync = pool.submit(harness.sync, connection)
        edit = pool.submit(change_description)
        sync.result(timeout=14)
        edit.result(timeout=14)
    assert _balance(client, CHECKING) == Decimal("-1180.00")
    assert _balance(client, CARD) == Decimal("1180.00")
    card = next(row for row in _register(client, CARD) if row["id"] == entry)
    assert card["description"] == "Example card payment label"
    assert card["clearing_status"] == "cleared"


def test_category_lines_bill_books_then_its_bank_row_takes_the_split(
    admin_client: TestClient,
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    assert (
        admin_client.post(
            "/categories",
            json={
                "name": "Example fees",
                "type": "category_expense",
                "path": "expenses.example_fees",
            },
        ).status_code
        == 201
    )
    occurrence = _schedule(
        admin_client,
        category=UTILITIES,
        lines=[
            {"category": UTILITIES, "amount": "-29.40"},
            {"category": "expenses.example_fees", "amount": "-9.00"},
        ],
    )
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    bank = _feed(amount="-38.40")
    _match(admin_client, occurrence, bank)
    assert _balance(admin_client, CHECKING) == Decimal("-38.40")
    assert _category_totals()[UTILITIES] == Decimal("29.40")
    assert _category_totals()["expenses.example_fees"] == Decimal("9.00")


def test_drift_reports_only_what_the_entry_cannot_explain(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    bank = {"id": "bank-deposit", "posted": _recent_epoch(2), "amount": "100.00"}
    harness.use_payload(payload_of([bank], balance="100.00"))
    connection_id = harness.connect()
    harness.map_new(connection_id, "Demo Checking", CHECKING)
    client = harness.client
    category = client.post(
        "/categories", json={"name": "Utilities", "type": "category_expense", "path": UTILITIES}
    )
    assert category.status_code == 201, category.text
    _entry(client, amount="-38.40", payee="Example merchant")

    harness.sync(connection_id)
    assert _drift_events(migrated_engine) == []
    account_id = client.get(f"/connections/{connection_id}/discovered").json()[0][
        "mapped_account_id"
    ]
    summary = client.get(f"/accounts/{account_id}").json()["bank_snapshot"]["comparison"]
    assert Decimal(summary["purser_balance"]) == Decimal("61.60")
    assert Decimal(summary["not_cleared_total"]) == Decimal("-38.40")
    assert Decimal(summary["unexplained_difference"]) == 0
    with _session() as session:
        assert digest.whats_new(session)["balance_drifts"] == []

    harness.use_payload(payload_of([bank], balance="114.36", balance_date=_recent_epoch(0)))
    harness.sync(connection_id)
    harness.sync(connection_id)
    assert [key.rsplit(":", 1)[1] for key in _drift_events(migrated_engine)] == ["14.3600"]
    with _session() as session:
        (line,) = digest.whats_new(session)["balance_drifts"]
        assert Decimal(line["delta"]) == Decimal("14.36")
    summary = client.get(f"/accounts/{account_id}").json()["bank_snapshot"]["comparison"]
    assert Decimal(summary["unexplained_difference"]) == Decimal("-14.36")


@pytest.mark.parametrize(
    ("marked", "amounts"),
    [
        (False, ("-26.60", "-18.40")),
        (True, ("-20.00", "-25.00")),
    ],
)
def test_manual_split_carries_to_a_different_bank_amount(
    admin_client: TestClient, marked: bool, amounts: tuple[str, str]
) -> None:
    _seed(admin_client)
    _connect(CHECKING)
    entry = _entry(admin_client, amount="-38.40", payee="Example workshop")
    lines = [
        {"category": UTILITIES, "amount": "-20.00"},
        {"category": DINING, "amount": "-18.40"},
    ]
    if marked:
        lines[1]["takes_difference"] = True
    result = admin_client.put(f"/transactions/{entry}/split", json={"lines": lines})
    assert result.status_code == 200, result.text
    bank = _feed(amount="-45.00", payee="EXAMPLE WORKSHOP ACH")
    match_id = _match(admin_client, entry, bank)
    detail = admin_client.get(f"/transactions/{bank}").json()
    assert detail["split"] is not None, detail
    assert [Decimal(line["amount"]) for line in detail["split"]["lines"]] == [
        Decimal(amount) for amount in amounts
    ]
    assert _balance(admin_client, CHECKING) == Decimal("-45.00")
    undone = admin_client.post(f"/matching/{match_id}/unmatch")
    assert undone.status_code == 200, undone.text
    source = admin_client.get(f"/transactions/{entry}").json()
    assert [Decimal(line["amount"]) for line in source["split"]["lines"]] == [
        Decimal("-20.00"),
        Decimal("-18.40"),
    ]
    assert admin_client.get(f"/transactions/{bank}").json()["category_path"] == UNCATEGORIZED


@pytest.mark.parametrize("card_first", [False, True])
def test_account_line_stays_counted_once_in_either_arrival_order(
    harness: FeedHarness, card_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from purser.feed import service

    monkeypatch.setattr(service, "after_sync", lambda window: window.close())
    client = harness.client

    def serve(checking: list[dict], card: list[dict]) -> None:
        harness.use_payload(
            multi_payload_of(
                [
                    account_of(checking, balance=None),
                    account_of(card, account_id="Example Card", balance=None),
                ]
            )
        )

    serve([], [])
    connection = harness.connect()
    harness.map_new(connection, "Demo Checking", CHECKING)
    response = client.post(
        f"/connections/{connection}/map",
        json={
            "external_id": "Example Card",
            "create": {"name": "Example Card", "type": "credit_card", "path": CARD},
        },
    )
    assert response.status_code == 200, response.text
    category = client.post(
        "/categories",
        json={
            "name": "Home maintenance",
            "type": "category_expense",
            "path": UTILITIES,
        },
    )
    assert category.status_code == 201, category.text
    dates = [(today() - timedelta(days=days)).strftime("%m/%d/%Y") for days in (60, 2)]
    imported = client.post(
        "/import/qif",
        json={
            "content": "!Account\nNExample Card\nTCCard\n^\n!Type:CCard\n"
            + "".join(
                f"D{date}\nT{value}\nPExample file history\n^\n"
                for date, value in zip(dates, ["-15.00", "100.00"], strict=True)
            ),
            "account_map": {"Example Card": CARD},
        },
    )
    assert imported.status_code == 200, imported.text
    history = Decimal("85.00")
    assert _balance(client, CARD) == history

    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    edited = client.put(
        f"/transactions/{entry}/split",
        json={
            "lines": [
                {"category": UTILITIES, "amount": "-400.00", "takes_difference": True},
                {"category": f"[{CARD}]", "amount": "-100.00"},
            ]
        },
    )
    assert edited.status_code == 200, edited.text
    assert _balance(client, CHECKING) == Decimal("-500.00")
    assert _balance(client, CARD) == history + Decimal("100.00")
    assert _view(client, CHECKING, "unmatched")[entry]["clearing_status"] == "not_cleared"
    assert _view(client, CARD, "unmatched")[entry]["clearing_status"] == "not_cleared"

    checking = {
        "id": "purchase",
        "posted": _recent_epoch(0),
        "amount": "-500.00",
        "description": "Example maintenance",
    }
    card = {
        "id": "payment",
        "posted": _recent_epoch(0),
        "amount": "100.00",
        "description": "Example payment",
    }
    if card_first:
        serve([], [card])
        harness.sync(connection)
        assert _balance(client, CARD) == history + Decimal("100.00")
    serve([checking], [card] if card_first else [])
    harness.sync(connection)
    (bank,) = _view(client, CHECKING, "posted")
    match_id = _match(client, entry, bank)
    assert _balance(client, CHECKING) == Decimal("-500.00")
    assert _balance(client, CARD) == history + Decimal("100.00")
    if not card_first:
        serve([checking], [card])
        harness.sync(connection)
    assert _balance(client, CARD) == history + Decimal("100.00")
    assert _view(client, CARD, "unmatched") == {}

    undo = client.post(f"/matching/{match_id}/unmatch")
    assert undo.status_code == 200, undo.text
    assert _balance(client, CARD) == history + Decimal("100.00")
    assert _view(client, CHECKING, "unmatched")[entry]["clearing_status"] == "not_cleared"
