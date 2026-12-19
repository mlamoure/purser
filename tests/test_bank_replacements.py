"""Forward settlement and undo through the real registers and bank importer."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import text

from purser import digest, matching
from purser.feed import service
from purser.ledger import tx_update
from tests.test_entry_counts_until_cleared import CARD, _balance, _match, _view
from tests.test_feed import RecordingBackend, _recent_epoch, account_of, multi_payload_of
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_hand_entry_settlement import CHECKING, DINING, UTILITIES, _entry, _session


def setup_pair(harness, monkeypatch):
    monkeypatch.setattr(service, "after_sync", lambda window: window.close())
    client = harness.client

    def serve(checking=(), card=()):
        harness.use_payload(
            multi_payload_of(
                [
                    account_of(list(checking), balance=None),
                    account_of(list(card), account_id="Example Card", balance=None),
                ]
            )
        )

    serve()
    con = harness.connect()
    harness.map_new(con, "Demo Checking", CHECKING)
    result = client.post(
        f"/connections/{con}/map",
        json={
            "external_id": "Example Card",
            "create": {"name": "Example Card", "type": "credit_card", "path": CARD},
        },
    )
    assert result.status_code == 200, result.text
    for name, path in (("Home maintenance", UTILITIES), ("Meals", DINING)):
        result = client.post(
            "/categories",
            json={
                "name": name,
                "type": "category_expense",
                "path": path,
            },
        )
        assert result.status_code == 201, result.text
    card_row = {
        "id": "payment",
        "posted": _recent_epoch(0),
        "amount": "100.00",
        "description": "Example payment",
    }
    checking_row = {
        "id": "purchase",
        "posted": _recent_epoch(0),
        "amount": "-500.00",
        "description": "Example maintenance",
        "pending": True,
    }
    return client, serve, con, checking_row, card_row


def lines():
    return [
        {"category": UTILITIES, "amount": "-400.00"},
        {"category": f"[{CARD}]", "amount": "-100.00"},
    ]


def save(client, tx, items):
    result = client.put(f"/transactions/{tx}/split", json={"lines": items})
    assert result.status_code == 200, result.text
    return result.json()


def test_marker_only_preserves_card_settlement(harness, monkeypatch):
    client, serve, con, _, receipt = setup_pair(harness, monkeypatch)
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    save(client, entry, lines())
    serve(card=[receipt])
    harness.sync(con)
    assert _balance(client, CARD) == Decimal("100.00")
    detail = client.get(f"/transactions/{entry}").json()
    marker_lines = lines()
    marker_lines[0]["takes_difference"] = True
    marker_lines[1]["backing_ids"] = detail["split"]["lines"][1]["backing_ids"]
    assert marker_lines[1]["backing_ids"], detail
    save(client, entry, marker_lines)
    assert _balance(client, CARD) == Decimal("100.00")


def test_vanished_pending_with_a_closed_destination_waits_for_release(harness, monkeypatch):
    client, serve, con, pending, receipt = setup_pair(harness, monkeypatch)
    serve(checking=[pending])
    harness.sync(con)
    (entry,) = _view(client, CHECKING, "pending")
    save(client, entry, lines())
    offset = {**receipt, "id": "offset", "amount": "-100.00", "description": "Example charge"}
    serve(checking=[pending], card=[receipt, offset])
    harness.sync(con)
    assert _balance(client, CARD) == Decimal("0.00")
    detail = client.get(f"/transactions/{entry}").json()
    assert detail["split"]["lines"][1]["merge_id"], detail
    (card_account,) = [a for a in client.get("/accounts").json() if a["path"] == CARD]
    result = client.post(f"/accounts/{card_account['id']}/close", json={})
    assert result.status_code == 200, result.text
    with _session() as session:
        before = session.scalar(
            text("SELECT count(*) FROM postings WHERE account_id = :account"),
            {"account": card_account["id"]},
        )
    serve(card=[receipt, offset])
    harness.sync(con)
    assert _balance(client, CHECKING) == Decimal("-500.00")
    account_url = f"/accounts/{card_account['id']}"
    assert Decimal(client.get(f"{account_url}/balance").json()["balance"]) == Decimal("0.00")
    assert client.get(account_url).json()["closed_at"] is not None
    with _session() as session:
        after = session.scalar(
            text("SELECT count(*) FROM postings WHERE account_id = :account"),
            {"account": card_account["id"]},
        )
        vanished = digest.whats_new(session)["pendings_vanished"]
        assert vanished["count"] == 1
    assert before == after
    current = client.get(f"/transactions/{entry}").json()
    assert current["split"]["lines"][1]["merge_id"] == detail["split"]["lines"][1]["merge_id"]
    assert client.post(f"{account_url}/reopen").status_code == 200
    harness.sync(con)
    assert _balance(client, CHECKING) == Decimal("0.00")


def test_vanished_pending_waits_when_undo_would_restore_a_closed_account_line(harness, monkeypatch):
    client, serve, con, pending, receipt = setup_pair(harness, monkeypatch)
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    save(client, entry, lines())
    offset = {**receipt, "id": "offset", "amount": "-100.00", "description": "Example charge"}
    serve(card=[receipt, offset])
    harness.sync(con)
    assert client.get(f"/transactions/{entry}").json()["split"]["lines"][1]["merge_id"]
    serve(checking=[pending], card=[receipt, offset])
    harness.sync(con)
    (bank,) = set(_view(client, CHECKING, "pending")) - {entry}
    _match(client, entry, bank)
    bank_lines = client.get(f"/transactions/{bank}").json()["split"]["lines"]
    merge_id = next(line["merge_id"] for line in bank_lines if line["target"] == f"[{CARD}]")
    response = client.delete(f"/merges/{merge_id}")
    assert response.status_code == 200, response.text
    save(
        client,
        bank,
        [{"category": UTILITIES, "amount": "-400.00"}, {"category": DINING, "amount": "-100.00"}],
    )
    assert _balance(client, CARD) == Decimal("0.00")
    (card,) = [a for a in client.get("/accounts").json() if a["path"] == CARD]
    url = f"/accounts/{card['id']}"
    response = client.post(f"{url}/close", json={})
    assert response.status_code == 200, response.text
    card_postings = text("SELECT id, amount FROM postings WHERE account_id = :account ORDER BY id")
    with _session() as session:
        before = session.execute(card_postings, {"account": card["id"]}).all()

    refund = {
        **pending,
        "id": "refund",
        "amount": "25.00",
        "description": "Example refund",
        "pending": False,
    }
    serve(checking=[refund], card=[receipt, offset])
    result = harness.sync(con)
    assert (result["imported"], result["voided_pendings"]) == (1, 0)
    assert set(_view(client, CHECKING, "pending")) == {bank}
    assert _balance(client, CHECKING) == Decimal("-475.00")
    with _session() as session:
        assert session.execute(card_postings, {"account": card["id"]}).all() == before
        vanished = digest.whats_new(session)["pendings_vanished"]
        assert vanished["count"] == 1
        assert [row["transaction_id"] for row in vanished["notable"]] == [bank]

    assert client.post(f"{url}/reopen").status_code == 200
    assert harness.sync(con)["voided_pendings"] == 1
    detail = client.get(f"/transactions/{entry}").json()
    assert detail["split"]["lines"][1]["target"] == f"[{CARD}]"


@pytest.mark.parametrize("marked_later", [False, True])
def test_vanished_pending_reopens_the_manual_split(harness, monkeypatch, marked_later):
    client, serve, con, pending, receipt = setup_pair(harness, monkeypatch)
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    save(client, entry, lines())
    serve(card=[receipt])
    harness.sync(con)
    detail = client.get(f"/transactions/{entry}").json()
    assert detail["split"]["lines"][1]["merge_id"], detail
    serve(checking=[pending], card=[receipt])
    harness.sync(con)
    (bank,) = [i for i in _view(client, CHECKING, "pending") if i != entry]
    _match(client, entry, bank)
    if marked_later:
        bank_split = client.get(f"/transactions/{bank}").json()["split"]["lines"]
        requested = lines()
        requested[0]["takes_difference"] = True
        requested[1]["backing_ids"] = bank_split[1]["backing_ids"]
        save(client, bank, requested)
    serve(card=[receipt])
    harness.sync(con)
    detail = client.get(f"/transactions/{entry}").json()
    assert detail["split"]["lines"][1]["target"] == f"[{CARD}]", detail["split"]["lines"]


def test_flat_match_restores_bank_payee(harness, monkeypatch):
    client, serve, con, pending, _ = setup_pair(harness, monkeypatch)
    pending = {**pending, "description": "EXAMPLE WORKSHOP BANK", "payee": "EXAMPLE WORKSHOP BANK"}
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    serve(checking=[pending])
    harness.sync(con)
    (bank,) = [i for i in _view(client, CHECKING, "pending") if i != entry]
    match_id = _match(client, entry, bank)
    assert client.get(f"/transactions/{bank}").json()["payee"] == "Example maintenance"
    result = client.post(f"/matching/{match_id}/unmatch")
    assert result.status_code == 200, result.text
    assert client.get(f"/transactions/{bank}").json()["payee"] == "EXAMPLE WORKSHOP BANK"


def test_chosen_payee_follows_the_matched_split_when_pending_posts(harness, monkeypatch):
    client, serve, con, pending, _ = setup_pair(harness, monkeypatch)
    pending = {**pending, "payee": "EXAMPLE WORKSHOP BANK"}
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    save(client, entry, lines())
    serve(checking=[pending])
    harness.sync(con)
    (bank,) = [i for i in _view(client, CHECKING, "pending") if i != entry]
    _match(client, entry, bank)
    assert client.get(f"/transactions/{bank}").json()["payee"] == "Example maintenance"
    serve(checking=[{k: v for k, v in pending.items() if k != "pending"}])
    harness.sync(con)
    assert client.get(f"/transactions/{bank}").json()["payee"] == "Example maintenance"


def test_paged_sync_and_another_merge_members_edit_preserve_settlement(harness, monkeypatch):
    client, serve, con, pending, receipt = setup_pair(harness, monkeypatch)
    receipt = {**receipt, "amount": "200.00"}
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    sibling = _entry(client, amount="-500.00", payee="Example workshop")
    save(client, entry, lines())
    save(client, sibling, lines())
    serve(checking=[pending], card=[receipt])
    harness.sync(con)
    (bank,) = set(_view(client, CHECKING, "pending")) - {entry, sibling}
    (card_row,) = _view(client, CARD, "posted")
    match = _match(client, entry, bank)
    merged = client.post(
        "/merges",
        json={
            "entries": [{"transaction_id": bank}, {"transaction_id": sibling}],
            "row_ids": [card_row],
        },
    )
    assert merged.status_code == 200, merged.text
    merge_id = merged.json()["merge_id"]
    with _session() as session:
        session.execute(
            text(
                "UPDATE connections SET last_fetch_at = now() - interval '65 days' WHERE id = :id"
            ),
            {"id": con},
        )
        session.commit()
    posted = {**pending, "pending": False}
    older = {**posted, "id": "older", "posted": _recent_epoch(60), "amount": "-10.00"}
    backend = RecordingBackend(
        lambda _, end: multi_payload_of(
            [
                account_of([older] if end else [posted], balance=None),
                account_of([] if end else [receipt], account_id="Example Card", balance=None),
            ]
        ),
        backfill=False,
    )
    harness.use_transport(backend.transport())
    editing = Event()
    preflight = Event()
    sibling_id = UUID(sibling)
    lock_rows = tx_update.lock_rows
    lock_bank_line = matching.lock_bank_line

    def pause_edit(session, txs, **options):
        lock_rows(session, txs, **options)
        if any(tx.stable_id == sibling_id for tx in txs):
            # Let the sync reach preflight while the edit holds its row
            # lock. The edit still needs the balance watermark to commit.
            session.execute(text("SET LOCAL lock_timeout TO '5s'"))
            editing.set()
            assert preflight.wait(10), "sync did not lock the other merge member before importing"

    def notice_preflight(session, row_id, **options):
        if row_id == sibling_id:
            preflight.set()
        return lock_bank_line(session, row_id, **options)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as workers:
        patch.setattr(tx_update, "lock_rows", pause_edit)
        patch.setattr(matching, "lock_bank_line", notice_preflight)
        edit = workers.submit(
            client.patch, f"/transactions/{sibling}", json={"payee": "Workshop correction"}
        )
        assert editing.wait(10)
        sync = workers.submit(harness.sync, con)
        assert edit.result(timeout=15).status_code == 200
        result = sync.result(timeout=15)
    assert (result["gap_windows"], result["imported"], result["voided_pendings"]) == (1, 2, 1)
    assert _balance(client, CHECKING) == Decimal("-1010.00")
    assert _balance(client, CARD) == Decimal("200.00")
    for tx in (bank, sibling):
        detail = client.get(f"/transactions/{tx}").json()
        assert detail["split"]["lines"][1]["merge_id"] == merge_id
    assert client.get(f"/transactions/{sibling}").json()["payee"] == "Workshop correction"

    undone = client.post(f"/matching/{match}/unmatch")
    assert undone.status_code == 200, undone.text
    detail = client.get(f"/transactions/{entry}").json()
    assert detail["split"]["lines"][1]["merge_id"] == merge_id
    assert _balance(client, CARD) == Decimal("200.00")


def test_historical_edit_preview_accepts_preserved_marker(harness, monkeypatch):
    client, serve, con, pending, _ = setup_pair(harness, monkeypatch)
    serve(checking=[pending])
    harness.sync(con)
    (bank,) = _view(client, CHECKING, "pending")
    marker_lines = lines()
    marker_lines[0]["takes_difference"] = True
    save(client, bank, marker_lines)
    serve(checking=[{k: v for k, v in pending.items() if k != "pending"}])
    harness.sync(con)
    assert client.get(f"/transactions/{bank}").json()["split"]["lines"][0]["takes_difference"]
    result = client.post(
        f"/transactions/{bank}/edit-preview",
        json={
            "account": CHECKING,
            "lines": marker_lines,
        },
    )
    assert result.status_code == 200, result.text


def test_all_account_split_with_an_amount_difference_keeps_its_account_lines(harness, monkeypatch):
    client, serve, con, pending, receipt = setup_pair(harness, monkeypatch)
    reserve = "assets.example_reserve"
    result = client.post(
        "/accounts", json={"name": "Example reserve", "type": "savings", "path": reserve}
    )
    assert result.status_code == 201, result.text
    entry = _entry(client, amount="-500.00", payee="Example maintenance")
    save(
        client,
        entry,
        [
            {"category": f"[{reserve}]", "amount": "-400.00"},
            {"category": f"[{CARD}]", "amount": "-100.00"},
        ],
    )
    serve(card=[receipt])
    harness.sync(con)
    detail = client.get(f"/transactions/{entry}").json()
    assert any(line.get("merge_id") for line in detail["split"]["lines"]), detail
    posted = {k: v for k, v in pending.items() if k != "pending"}
    serve(checking=[{**posted, "amount": "-550.00"}], card=[receipt])
    harness.sync(con)
    (bank,) = _view(client, CHECKING, "posted")
    _match(client, entry, bank)
    # Decision 308: account lines are never released or rebuilt on a
    # difference. The bank row takes the split as written, its card line
    # keeps its merge, and the difference waits on the uncategorized
    # placeholder, which flags the row for review; no split card.
    detail = client.get(f"/transactions/{bank}").json()
    assert detail["split"] is not None, detail
    assert [(line["target"], Decimal(line["amount"])) for line in detail["split"]["lines"]] == [
        (f"[{reserve}]", Decimal("-400.00")),
        (f"[{CARD}]", Decimal("-100.00")),
        ("expenses.uncategorized", Decimal("-50.00")),
    ]
    assert any(line.get("merge_id") for line in detail["split"]["lines"]), detail
    assert detail["needs_review"] is True and detail["review_reason"] == "uncategorized"
    assert client.get("/suggestions", params={"kind": "split"}).json() == []
    assert _balance(client, CARD) == Decimal("100.00")
