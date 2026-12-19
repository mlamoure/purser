"""Posted corrections keep bank history, explicit matches and one reversible receipt."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from purser import historical_edits
from tests.conftest import today
from tests.test_matching import _imported
from tests.test_merges import PLAN, _payload, _two_checks, harness  # noqa: F401
from tests.test_migration_merges import scratch_db  # noqa: F401
from tests.test_splits import CHECKING, SALARY, TAXES, _head, _ok, _postings, seeded  # noqa: F401
from tests.test_splits_feed import _row


def preview(client, anchor, body):
    return _ok(client.post(f"/transactions/{anchor}/edit-preview", json=body))


def apply(client, anchor, body, p, **extra):
    return client.post(
        f"/transactions/{anchor}/edit-apply",
        json={**body, "preview_token": p["preview_token"], "retry_key": str(uuid.uuid4()), **extra},
    )


def undo(client, result):
    return _ok(client.post(f"/transactions/edits/{result['edit_id']}/undo"))


@pytest.mark.usefixtures("seeded")
def test_fragments_preview_retry_and_restore(client, migrated_engine, monkeypatch):
    anchor = _imported(client, migrated_engine, CHECKING, "100", today())
    source = _imported(client, migrated_engine, CHECKING, "-20", today())
    body = {
        "source_ids": [source],
        "amount": "80",
        "lines": [{"category": SALARY, "amount": "100"}, {"category": TAXES, "amount": "-20"}],
    }
    before = _postings(migrated_engine, source)
    p = preview(client, anchor, body)
    assert {r["transaction_id"] for r in p["affected"]} == {source, anchor}
    assert all(delta["account"] != CHECKING for delta in p["deltas"])
    assert _head(source) == source
    # A failure after the first correction rolls back the whole operation.
    original = historical_edits._correct

    def fail(session, row, *args):
        if str(row.id) == source:
            raise historical_edits.ledger.LedgerError("interrupted")
        return original(session, row, *args)

    with monkeypatch.context() as m:
        m.setattr(historical_edits, "_correct", fail)
        assert apply(client, anchor, body, p).status_code == 422
    assert _head(anchor) == anchor and _head(source) == source
    retry = str(uuid.uuid4())
    result = _ok(apply(client, anchor, body, p, retry_key=retry))
    assert result["transaction_id"] == anchor
    assert result == _ok(apply(client, anchor, body, p, retry_key=retry))
    assert (
        apply(client, anchor, {**body, "payee": "Another edit"}, p, retry_key=retry).status_code
        == 409
    )
    assert apply(client, anchor, body, p).status_code == 409
    assert _postings(migrated_engine, source) == before
    register = _ok(client.get("/transactions", params={"account": CHECKING, "status": "posted"}))
    assert [item["id"] for item in register["items"]] == [result["transaction_id"]]
    assert client.post(f"/transactions/{_head(source)}/restore").status_code == 422
    restored = undo(client, result)
    assert restored["transaction_id"] == anchor
    assert restored == undo(client, result)
    assert _postings(migrated_engine, _head(restored["transaction_id"])) == _postings(
        migrated_engine, anchor
    )
    assert _postings(migrated_engine, _head(source)) == before


@pytest.mark.usefixtures("seeded")
def test_zero_net_closed_and_new_booking_refusal(client, migrated_engine):
    anchor = _imported(client, migrated_engine, CHECKING, "4", today())
    source = _imported(client, migrated_engine, CHECKING, "-4", today())
    with migrated_engine.connect() as con:
        account = str(con.scalar(text("SELECT id FROM accounts WHERE path=:p"), {"p": CHECKING}))
    _ok(client.post(f"/accounts/{account}/close", json={}))
    body = {
        "source_ids": [source],
        "amount": "0",
        "lines": [{"category": SALARY, "amount": "4"}, {"category": TAXES, "amount": "-4"}],
    }
    result = _ok(apply(client, anchor, body, preview(client, anchor, body)))
    assert dict(_postings(migrated_engine, _head(result["transaction_id"])))[CHECKING] == Decimal(
        "0"
    )
    undo(client, result)
    assert (
        client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": TAXES,
                "amount": "4",
                "date": today().isoformat(),
            },
        ).status_code
        == 422
    )


def test_shared_contribution_and_compatible_edit(harness, migrated_engine):  # noqa: F811
    cid, a, b, pays = _two_checks(harness)
    client = harness.client
    harness.use_payload(_payload(pays, [_row("contribution", 1, "300", "Contribution")], "300"))
    harness.sync(cid)
    (item,) = client.get("/merges", params={"account": PLAN}).json()
    row = item["rows"][0]["transaction_id"]
    made = _ok(
        client.post(
            "/merges",
            json={"entries": [{"transaction_id": a}, {"transaction_id": b}], "row_ids": [row]},
        )
    )
    record = made["rows"][0]["transaction_id"]
    anchor = _head(a)
    check = _ok(client.get(f"/transactions/{anchor}"))
    lines = [
        {"category": line["target"], "amount": line["amount"], "memo": "Revised memo"}
        for line in check["split"]["lines"]
    ]
    body = {"lines": lines}
    p = preview(client, anchor, body)
    assert p["remove_matches"] == []
    anchor = _ok(apply(client, anchor, body, p))["transaction_id"]
    assert made["merge_id"] in {
        line.get("merge_id")
        for line in _ok(client.get(f"/transactions/{anchor}"))["split"]["lines"]
    }
    change = {"category": SALARY, "account": CHECKING}
    p = preview(client, anchor, change)
    assert p["remove_matches"][0]["id"] == made["merge_id"]
    assert {anchor, b, record} == {r["transaction_id"] for r in p["affected"]}
    assert apply(client, anchor, change, p).status_code == 409
    before = _ok(client.get(f"/transactions/{record}"))
    result = _ok(apply(client, anchor, change, p, remove_matches=True))
    after = _ok(client.get(f"/transactions/{_head(record)}"))
    assert before["date"] == after["date"]
    assert before["amount"] == after["amount"]
    undo(client, result)
    restored = _ok(client.get(f"/transactions/{_head(a)}"))
    assert any(line.get("merge_id") for line in restored["split"]["lines"])


@pytest.mark.usefixtures("seeded")
def test_transfer_detach_selected_side_and_restore(client, migrated_engine):
    from datetime import timedelta

    from tests.test_splits import SAVINGS

    out = _imported(client, migrated_engine, CHECKING, "-20", today() - timedelta(days=2))
    inc = _imported(client, migrated_engine, SAVINGS, "20", today())
    anchor = _ok(
        client.post("/matching/confirm-transfer", json={"outgoing_id": out, "incoming_id": inc})
    )["merged_transaction_id"]
    labels = {"payee": "Savings"}
    p = preview(client, anchor, labels)
    assert p["remove_matches"] == []
    edited = _ok(apply(client, anchor, labels, p))["transaction_id"]
    change = {"account": CHECKING, "category": TAXES, "amount": "-22"}
    p = preview(client, edited, change)
    assert p["remove_matches"][0]["kind"] == "transfer"
    assert {r["transaction_id"] for r in p["affected"]} == {edited, out, inc}
    result = _ok(apply(client, edited, change, p, remove_matches=True))
    kept = _ok(client.get(f"/transactions/{_head(inc)}"))
    assert Decimal(kept["amount"]) == Decimal("20") and kept["date"] == today().isoformat()
    restored = _ok(client.get(f"/transactions/{undo(client, result)['transaction_id']}"))
    assert restored["is_transfer"] and restored["payee"] == "Savings"
    assert dict(_postings(migrated_engine, restored["id"]))[CHECKING] == Decimal("-20")


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("label_first", [False, True])
def test_flattening_a_matched_transfer_previews_and_restores_both_links(
    client, migrated_engine, label_first
):
    from tests.test_splits import SAVINGS

    out = _imported(client, migrated_engine, CHECKING, "-20", today())
    incoming = _imported(client, migrated_engine, SAVINGS, "20", today())
    transfer = _ok(
        client.post(
            "/matching/confirm-transfer",
            json={
                "outgoing_id": out,
                "incoming_id": incoming,
            },
        )
    )["merged_transaction_id"]
    expected = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": TAXES,
            "amount": "-20",
            "date": today().isoformat(),
            "status": "expected",
        },
    ).json()["id"]
    _ok(client.post("/matching/match", json={"expected_id": expected, "posted_id": transfer}))
    if label_first:
        label = {"payee": "Earlier label"}
        transfer = _ok(apply(client, transfer, label, preview(client, transfer, label)))[
            "transaction_id"
        ]
    change = {"account": CHECKING, "category": TAXES}
    view = preview(client, transfer, change)
    assert {m["kind"] for m in view["remove_matches"]} == {"transfer", "settlement"}
    result = _ok(apply(client, transfer, change, view, remove_matches=True))
    restored = undo(client, result)
    again = preview(client, restored["transaction_id"], change)
    assert {m["kind"] for m in again["remove_matches"]} == {"transfer", "settlement"}


@pytest.mark.usefixtures("seeded")
def test_settlement_preserved_on_memo_and_released_explicitly(client, migrated_engine):
    source = _imported(client, migrated_engine, CHECKING, "100", today())
    expected = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": SALARY,
            "amount": "100",
            "date": today().isoformat(),
            "status": "expected",
        },
    ).json()["id"]
    m = _ok(client.post("/matching/match", json={"expected_id": expected, "posted_id": source}))
    source = _head(source)
    label = {"payee": ""}
    p = preview(client, source, label)
    assert p["remove_matches"] == []
    source = _ok(apply(client, source, label, p))["transaction_id"]
    assert _ok(client.get(f"/transactions/{source}"))["payee"] is None
    assert client.patch(f"/transactions/{source}", json={"amount": "102"}).status_code == 422
    body = {"amount": "102"}
    p = preview(client, source, body)
    assert p["remove_matches"][0]["id"] == m["id"]
    result = _ok(apply(client, source, body, p, remove_matches=True))
    restored = undo(client, result)
    assert Decimal(
        _ok(client.get(f"/transactions/{restored['transaction_id']}"))["amount"]
    ) == Decimal("100")


@pytest.mark.parametrize("account_type", ["savings", "brokerage"])
def test_historical_edit_reseats_opening_figure(db_session, account_type):
    from purser import starting_balance
    from purser.core import ledger as core
    from tests.test_merges_starting_figure import _paycheck, _token
    from tests.test_starting_balance import _at, _fed

    plan, _ = _fed(
        db_session,
        bank_balance="5000.00",
        rows=[(190, Decimal("200"), core.Status.POSTED), (30, Decimal("200"), core.Status.POSTED)],
        type_=account_type,
    )
    if account_type == "brokerage":
        from purser.models import RawFetch

        fetch = db_session.scalars(
            select(RawFetch).where(RawFetch.connection_id == plan.connection_id)
        ).one()
        starting_balance.land(
            db_session,
            account=plan,
            landing=starting_balance.Landing(today(), Decimal("5000"), fetch.id, trusted=True),
        )
    else:
        starting_balance.set_from_bank(db_session, account_id=plan.id, actor_token_id=None)
    pay, salary = _paycheck(db_session, 330)
    actor = _token(db_session)
    cmd = historical_edits.HistoricalEditIn.model_validate(
        {
            "lines": [
                {"category": str(salary.path), "amount": "800"},
                {"category": f"[{plan.path}]", "amount": "-100"},
            ]
        }
    )
    p = historical_edits.preview(db_session, pay.id, cmd, actor)
    assert not any(d["account"] == plan.path for d in p["deltas"])
    receipt = historical_edits.apply(
        db_session,
        pay.id,
        cmd,
        actor,
        approved=p["preview_token"],
        retry=uuid.uuid4(),
        remove_matches=False,
    )
    assert _at(db_session, plan, today()) == Decimal("5000")
    historical_edits.undo(db_session, uuid.UUID(receipt["edit_id"]), actor)
    assert _at(db_session, plan, today()) == Decimal("5000")


def test_receipt_migration_roundtrip_and_downgrade_refusal(scratch_db):  # noqa: F811
    from alembic import command
    from sqlalchemy.exc import DBAPIError

    cfg, engine = scratch_db
    command.upgrade(cfg, "0104")
    command.downgrade(cfg, "0103")
    command.upgrade(cfg, "0104")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO historical_edits (id, preview_token, result_enc) "
                "VALUES(gen_random_uuid(), 'test', decode('00','hex'))"
            )
        )
    with pytest.raises(DBAPIError, match="historical edit receipts exist"):
        command.downgrade(cfg, "0103")


@pytest.mark.usefixtures("seeded")
def test_expected_transfer_can_stay_settled_by_a_single_bank_side(client, migrated_engine):
    from tests.test_splits import SAVINGS

    anchor = _imported(client, migrated_engine, CHECKING, "100", today())
    expected = client.post(
        "/transactions/transfer",
        json={
            "from_account": SAVINGS,
            "to_account": CHECKING,
            "amount": "100",
            "date": today().isoformat(),
            "status": "expected",
        },
    ).json()["id"]
    _ok(client.post("/matching/match", json={"expected_id": expected, "posted_id": anchor}))
    body = {
        "lines": [
            {"category": SALARY, "amount": "105", "memo": "pay"},
            {"category": TAXES, "amount": "-5"},
        ]
    }
    anchor = _head(anchor)
    view = preview(client, anchor, body)
    assert not view["remove_matches"]
    anchor = _ok(apply(client, anchor, body, view))["transaction_id"]
    body["lines"][0]["memo"] = "Revised pay memo"
    assert not preview(client, anchor, body)["remove_matches"]


@pytest.mark.usefixtures("seeded")
@pytest.mark.parametrize("edit_incoming", [False, True])
def test_edit_releases_converted_transfer_back_to_both_bank_sides(
    client, migrated_engine, edit_incoming
):
    from datetime import timedelta

    import purser.db
    from purser import transfers
    from tests.test_splits import SAVINGS, _balances

    old_date = today() - timedelta(days=2)
    outgoing = _imported(client, migrated_engine, CHECKING, "-20", old_date)
    transfer = _ok(client.patch(f"/transactions/{outgoing}", json={"category": f"[{SAVINGS}]"}))[
        "id"
    ]
    incoming = _imported(client, migrated_engine, SAVINGS, "20", today())
    with purser.db.get_sessionmaker().begin() as session:
        row = historical_edits.ledger.get_transaction(session, uuid.UUID(incoming))
        leg = historical_edits.splits.own_leg(row)
        transfers._absorb_row(
            session,
            row=row,
            transfer=historical_edits.ledger.get_transaction(session, uuid.UUID(_head(transfer))),
            account_id=leg.account_id,
            amount=leg.amount,
            signal="explicit",
            actor_token_id=None,
        )
    labels = {"payee": "Labeled transfer"}
    transfer = _ok(apply(client, transfer, labels, preview(client, transfer, labels)))[
        "transaction_id"
    ]
    same = {"account": CHECKING, "category": f"[{SAVINGS}]"}
    assert not preview(client, transfer, same)["remove_matches"]
    side, amount = (SAVINGS, "22") if edit_incoming else (CHECKING, "-22")
    change = {"account": side, "amount": amount}
    view = preview(client, transfer, change)
    assert [m["kind"] for m in view["remove_matches"]] == ["transfer"]
    assert [(i["account"], Decimal(i["amount"])) for i in view["deltas"]] == [
        (side, Decimal("2" if edit_incoming else "-2"))
    ]
    result = _ok(apply(client, transfer, change, view, remove_matches=True))
    details = _ok(client.get(f"/transactions/{result['transaction_id']}"))
    assert details["date"] == (today() if edit_incoming else old_date).isoformat()
    balances = _balances(client)
    assert balances[CHECKING] == Decimal("-20" if edit_incoming else "-22")
    assert balances[SAVINGS] == Decimal("22" if edit_incoming else "20")
    restored = undo(client, result)
    assert _ok(client.get(f"/transactions/{restored['transaction_id']}"))["is_transfer"]
    assert _balances(client)[SAVINGS] == Decimal("20")


def test_same_bank_row_can_still_back_two_lines_on_one_split(harness):  # noqa: F811
    from tests.test_merges import PAYROLL, _connect, _live

    pays = [_row("gross", 10, "700", PAYROLL)]
    cid = _connect(harness, pays)
    client = harness.client
    anchor = next(r["id"] for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
    lines = [
        {"category": SALARY, "amount": "1000"},
        {"category": f"[{PLAN}]", "amount": "-100", "memo": "Regular"},
        {"category": f"[{PLAN}]", "amount": "-200", "memo": "Bonus"},
    ]
    anchor = _ok(client.put(f"/transactions/{anchor}/split", json={"lines": lines}))[
        "transaction_id"
    ]
    harness.use_payload(_payload(pays, [_row("deposit", 1, "300", "Contribution")], "300"))
    harness.sync(cid)
    row = next(r["id"] for r in _live(client, PLAN) if r["payee"] == "Contribution")
    repeated = [lines[0], *[{**line, "backing_ids": [row]} for line in lines[1:]]]
    refused = client.post(f"/transactions/{anchor}/edit-preview", json={"lines": repeated})
    assert refused.status_code == 422 and "only one line" in refused.text
    made = _ok(
        client.post(
            "/merges",
            json={
                "entries": [
                    {"transaction_id": anchor, "line": 2},
                    {"transaction_id": anchor, "line": 3},
                ],
                "row_ids": [row],
            },
        )
    )
    record = made["rows"][0]["transaction_id"]
    repeated = [lines[0], *[{**line, "backing_ids": [record]} for line in reversed(lines[1:])]]
    repeated[1]["memo"] = "Revised bonus"
    body = {"lines": repeated}
    p = preview(client, anchor, body)
    assert p["remove_matches"] == []
    shown = next(item for item in p["affected"] if item["transaction_id"] == anchor)
    assert sorted(Decimal(i["amount"]) for i in shown["postings"] if i["account"] == PLAN) == [
        100,
        200,
    ]
    edited = _ok(apply(client, anchor, body, p))
    live = _ok(client.get(f"/transactions/{edited['transaction_id']}"))["split"]["lines"]
    assert all(line["backing_ids"] == [record] for line in live if line["kind"] == "account")
    assert live[1]["memo"] == "Revised bonus"
    undo(client, edited)


def test_legacy_split_memo_preserves_its_bank_rows_and_failed_apply_rolls_back(
    clean_db, db_session
):
    from purser import ledger, splits
    from tests.test_merges_starting_figure import _token
    from tests.test_migration_merges import Ledger, _balances

    book = Ledger(db_session)
    backer = book.row(book.plan, "100", 10)
    tx = book.backed_split("700", 12, [(book.plan, "-100", [backer])])
    token = _token(db_session)
    req = historical_edits.HistoricalEditIn.model_validate(
        {
            "lines": [
                {"category": SALARY, "amount": "800"},
                {
                    "category": f"[{book.plan.path}]",
                    "amount": "-100",
                    "memo": "Edited",
                    "backing_ids": [backer.id],
                },
            ]
        }
    )
    db_session.commit()
    before = _balances(db_session)
    state = dict(db_session.info)
    view = historical_edits.preview(db_session, tx.id, req, token)
    assert not view["remove_matches"] and db_session.info == state
    with pytest.raises(historical_edits.StaleEdit):
        historical_edits.apply(
            db_session,
            tx.id,
            req,
            token,
            approved="stale",
            remove_matches=False,
            retry=uuid.uuid4(),
        )
    assert db_session.info == state
    db_session.commit()
    assert historical_edits._head(db_session, tx.id).id == tx.id
    result = historical_edits.apply(
        db_session,
        tx.id,
        req,
        token,
        approved=view["preview_token"],
        remove_matches=False,
        retry=uuid.uuid4(),
    )
    head = ledger.get_transaction(db_session, uuid.UUID(result["transaction_id"]))
    assert [c.id for c in splits.current_backers(db_session, head)] == [backer.id]
    assert _balances(db_session) == before
    restored = historical_edits.undo(db_session, uuid.UUID(result["edit_id"]), token)
    head = ledger.get_transaction(db_session, uuid.UUID(restored["transaction_id"]))
    assert [c.id for c in splits.current_backers(db_session, head)] == [backer.id]


def test_undo_restores_auto_match_card_and_its_undo_action(harness):  # noqa: F811
    from tests.test_merges import PAYROLL, _connect, _live, _split

    pays = [_row("pay", 10, "700", PAYROLL)]
    cid = _connect(harness, pays)
    client = harness.client
    paycheck = next(r["id"] for r in _live(client, CHECKING) if r["payee"] == PAYROLL)
    anchor = _split(client, paycheck, "-100")
    harness.use_payload(_payload(pays, [_row("bank", 1, "100", "Contribution")], "100"))
    assert harness.sync(cid)["split_backing_attached"] == 1
    (card,) = client.get("/suggestions/attached-automatically").json()
    anchor = _head(anchor)
    body = {"category": SALARY}
    result = _ok(apply(client, anchor, body, preview(client, anchor, body), remove_matches=True))
    assert client.get("/suggestions/attached-automatically").json() == []
    undo(client, result)
    (restored,) = client.get("/suggestions/attached-automatically").json()
    assert restored["suggestion_id"] == card["suggestion_id"]
    _ok(client.post(f"/suggestions/{restored['suggestion_id']}/undo"))
    assert not client.get("/suggestions/attached-automatically").json()


@pytest.mark.usefixtures("seeded")
def test_concurrent_retry_creates_one_receipt(client, migrated_engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    anchor = _imported(client, migrated_engine, CHECKING, "100", today())
    body = {"amount": "101"}
    view = preview(client, anchor, body)
    retry = str(uuid.uuid4())
    together = Barrier(2)

    def submit():
        together.wait(timeout=10)
        return _ok(apply(client, anchor, body, view, retry_key=retry))

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = [workers.submit(submit) for _ in range(2)]
        assert first.result(timeout=30) == second.result(timeout=30)
    with migrated_engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM historical_edits")) == 1
    assert Decimal(_ok(client.get(f"/transactions/{_head(anchor)}"))["amount"]) == Decimal("101")


def test_undo_restores_folded_bank_row_kept_by_upgrade(clean_db, db_session, monkeypatch):
    from purser import ledger, merges
    from tests.test_merges_legacy_lines import _left_line
    from tests.test_merges_starting_figure import _token
    from tests.test_migration_merges import Ledger

    book = Ledger(db_session)
    tx, _ = _left_line(book, "closed_own_account", monkeypatch)
    token = _token(db_session)
    req = historical_edits.HistoricalEditIn(category=str(book.salary.path))
    view = historical_edits.preview(db_session, tx.id, req, token)
    assert {m["kind"] for m in view["remove_matches"]} == {"merge", "legacy_backing"}
    result = historical_edits.apply(
        db_session,
        tx.id,
        req,
        token,
        approved=view["preview_token"],
        remove_matches=True,
        retry=uuid.uuid4(),
    )
    restored = historical_edits.undo(db_session, uuid.UUID(result["edit_id"]), token)
    head = ledger.get_transaction(db_session, uuid.UUID(restored["transaction_id"]))
    (line,) = merges.split_entries(db_session, head)
    assert line.kept and line.legacy
