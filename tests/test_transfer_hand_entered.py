"""A row entered by hand is offered as the other side of a transfer (issue
#1229, DESIGN decision 242).

The transfer pool took only bank rows (import rows and the rows that carry
one on), so a row a person or an agent typed never paired: no card, no line
in the register's list, nothing in "Transfer to"'s picker, which then made a
second side next to it. A hand row (origin human or agent, no schedule, no
bank line behind it; pending, posted, or an open hand entry) now joins the
pool that suggestions read. The pair criteria are unchanged. Automatic
linking stays on bank rows, except that an active transfer rule covering the
pair links a posted hand row on its own. Two open hand entries never pair. A
hand row joins a transfer's waiting side only when no row filled it yet; a
bank row still joins a side only a hand row filled (decision 196). Saving a
row answers its transfer candidates.

Synthetic data only; dates come from the pinned clock.
"""

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.db
from tests import bank_text
from tests.revision_rows import live_revision_id
from tests.test_auto_match import _recommend
from tests.test_hand_entry_settlement import _connect
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_transfer_link_window import _activate, _merged_into
from tests.test_transfer_pair_suggestions import (
    CHECKING,
    SAVINGS,
    _ago,
    _candidates,
    _cards,
    _categorize_pass,
    _categorize_rule,
    _decide,
    _not_a_transfer,
    _pass,
    _rebuild,
    _stored_balance,
    seeded,  # noqa: F401 (fixture)
)

WALLET = "assets.wallet"
GIFTS = "income.gifts"
BANK_TEXT = "EXAMPLE BANK WEB DEBIT 8812"  # no transfer word, no account name


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def wallet(seeded: dict[str, str], client: TestClient) -> dict[str, str]:  # noqa: F811
    """``seeded`` plus a wallet kept by hand (no feed) and an income category."""
    resp = client.post("/accounts", json={"name": "Wallet", "type": "cash", "path": WALLET})
    assert resp.status_code == 201, resp.text
    ids = {**seeded, WALLET: resp.json()["id"]}
    resp = client.post(
        "/categories", json={"name": "Gifts", "type": "category_income", "path": GIFTS}
    )
    assert resp.status_code == 201, resp.text
    return ids


def _hand(
    client: TestClient,
    account: str,
    amount: str,
    days_ago: int,
    *,
    status: str = "posted",
    category: str | None = None,
    description: str = "from checking",
) -> dict[str, Any]:
    """A row typed by hand (origin human); the save's answer."""
    resp = bank_text.post(
        client,
        "/transactions",
        json={
            "account": account,
            "category": category or (GIFTS if Decimal(amount) > 0 else "expenses.utilities"),
            "amount": amount,
            "date": _ago(days_ago).isoformat(),
            "status": status,
            "description": description,
        },
    )
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _bank(
    client: TestClient, engine: Engine, account: str, amount: str, days_ago: int, **kw: Any
) -> str:
    return _imported(
        client,
        engine,
        account,
        amount,
        _ago(days_ago),
        payee=kw.pop("payee", BANK_TEXT),
        content_hash=f"hash-{uuid.uuid4()}",
        **kw,
    )


def _pairs(client: TestClient) -> set[tuple[str, str]]:
    return {(c["outgoing_id"], c["incoming_id"]) for c in _candidates(client)}


def _row(engine: Engine, tx_id: str) -> tuple[str, str | None]:
    with engine.connect() as conn:
        status, superseded_by = conn.execute(
            text("SELECT status, superseded_by::text FROM transactions WHERE id = :id"),
            {"id": tx_id},
        ).one()
    return str(status), superseded_by


def _confirm(client: TestClient, out_id: str, in_id: str) -> Any:
    return client.post(
        "/matching/confirm-transfer", json={"outgoing_id": out_id, "incoming_id": in_id}
    )


def _wallet_rule(client: TestClient, ids: dict[str, str]) -> str:
    resp = client.post(
        "/rules",
        json={
            "type": "transfer_link",
            "pair_account_a": ids[CHECKING],
            "pair_account_b": ids[WALLET],
        },
    )
    assert resp.status_code == 201, resp.text
    rule_id: str = resp.json()["id"]
    return rule_id


def _turn_on(client: TestClient, rule_id: str) -> int:
    """Activate a rule, confirming whatever it projects; the projection."""
    resp = client.post(f"/rules/{rule_id}/state", json={"state": "active"})
    if resp.status_code == 200:
        return 0
    assert resp.status_code == 422, resp.text
    return _activate(client, rule_id)


class TestTheSuggestionPool:
    def test_a_hand_row_pairs_with_a_bank_row_in_the_list_and_the_inbox(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2)["id"]

        assert (bank, hand) in _pairs(client)
        _pass()
        (card,) = _cards(client, "open")
        assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (bank, hand)

        resp = _decide(client, card["id"], decision="accept")

        assert resp.status_code == 200, resp.text
        assert _row(migrated_engine, hand)[0] == "void"
        assert _row(migrated_engine, bank)[0] == "void"
        _rebuild()
        assert _stored_balance(client, wallet[WALLET]) == Decimal("50.00")

    def test_the_list_names_each_side_s_account_and_date(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        _hand(client, WALLET, "50.00", 2)

        (pair,) = [c for c in _candidates(client) if c["outgoing_id"] == bank]

        assert pair["outgoing_account_name"] == "Everyday"
        assert pair["incoming_account_name"] == "Wallet"
        assert pair["outgoing_date"] == _ago(3).isoformat()
        assert pair["incoming_date"] == _ago(2).isoformat()

    def test_a_hand_row_of_any_status_pairs_and_its_card_does_not_wait(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """A hand row is no bank pending row: nothing re-posts it, so its card
        is filed whatever its status (decision 242, after decision 223)."""
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-75.00", 3)
        entry = _hand(client, SAVINGS, "75.00", 2, status="expected")["id"]
        bank_two = _bank(client, migrated_engine, CHECKING, "-60.00", 3)
        pending = _hand(client, SAVINGS, "60.00", 2, status="pending")["id"]

        assert {(bank, entry), (bank_two, pending)} <= _pairs(client)
        _pass()
        drafts = {(c["draft"]["outgoing_id"], c["draft"]["incoming_id"]) for c in _cards(client)}
        assert {(bank, entry), (bank_two, pending)} <= drafts

    def test_two_open_hand_entries_never_pair(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _connect(CHECKING, SAVINGS)
        out = _hand(client, CHECKING, "-80.00", 2, status="expected")
        into = _hand(client, SAVINGS, "80.00", 2, status="expected")

        assert out["transfer_candidates"] == []
        assert into["transfer_candidates"] == []
        assert (out["id"], into["id"]) not in _pairs(client)

    def test_an_entry_a_match_proposal_names_is_not_offered(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import matching

        _connect(SAVINGS)
        _recommend(client)
        entry = _hand(client, SAVINGS, "75.00", 1, status="expected")["id"]
        _bank(client, migrated_engine, SAVINGS, "75.00", 1)
        with purser.db.get_sessionmaker()() as session:
            matching.run_matching(session)
            session.commit()
        bank = _bank(client, migrated_engine, CHECKING, "-75.00", 2)

        assert not any(entry in pair for pair in _pairs(client))
        assert not any(bank in pair and entry in pair for pair in _pairs(client))

    def test_a_hand_made_transfer_and_a_split_are_not_hand_rows(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": WALLET,
                "amount": "40.00",
                "date": _ago(2).isoformat(),
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        assert "transfer_candidates" not in resp.json()
        _bank(client, migrated_engine, SAVINGS, "40.00", 2)

        assert not any(resp.json()["id"] in pair for pair in _pairs(client))


class TestRepresentedEntries:
    def test_the_batched_read_equals_the_one_entry_at_a_time_read(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """``_represented_entries`` reads candidates per account and run of
        dates, and rejections at once: the same answer as the matcher's own
        per-entry test."""
        from sqlalchemy import select

        from purser import appsettings, matching
        from purser import ledger as ledger_service
        from purser.models import Transaction

        _connect(SAVINGS, WALLET)
        # A fit the person rejected for its entry: read first, alone.
        _recommend(client)
        rejected = _hand(client, WALLET, "-20.00", 2, status="expected")["id"]
        _bank(client, migrated_engine, WALLET, "-20.00", 2)
        with purser.db.get_sessionmaker()() as session:
            matching.run_matching(session)
            session.commit()
        (proposal,) = client.get("/matching/proposed").json()
        assert client.post(f"/matching/{proposal['id']}/reject").status_code == 200
        fit = _hand(client, SAVINGS, "30.00", 2, status="expected")["id"]
        _bank(client, migrated_engine, SAVINGS, "30.00", 1)
        far = _hand(client, SAVINGS, "30.00", 40, status="expected")["id"]
        far_fit = _hand(client, SAVINGS, "30.00", 60, status="expected")["id"]
        _bank(client, migrated_engine, SAVINGS, "30.00", 63)
        outside = _hand(client, SAVINGS, "45.00", 3, status="expected")["id"]
        _bank(client, migrated_engine, SAVINGS, "45.00", 12)
        opposite = _hand(client, WALLET, "20.00", 2, status="expected")["id"]
        ids = [rejected, fit, far, far_fit, outside, opposite]

        with purser.db.get_sessionmaker()() as session:
            entries = list(
                session.execute(
                    select(Transaction).where(Transaction.id.in_([uuid.UUID(i) for i in ids]))
                ).scalars()
            )
            days = appsettings.entry_match_days()
            claimed = ledger_service.trade_cash_lineage_set(session)
            one_by_one = set()
            for entry in entries:
                leg = matching._real_leg(entry)
                assert leg is not None
                refused = matching._rejected_rows(session, entry)
                if any(
                    row.id not in refused
                    and matching._entry_fit(entry, row, leg.account_id, days) is not None
                    for row in matching._candidates_for(
                        session, leg.account_id, entry.date, claimed, days=days
                    )
                ):
                    one_by_one.add(entry.id)
            batched = matching._represented_entries(session, entries)

        assert batched == one_by_one
        assert {str(i) for i in batched} == {fit, far_fit}


class TestTransferTo:
    def test_the_picker_offers_a_hand_row_past_the_window_both_ways(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Today's double count: "Transfer to" found no row past the window
        and the register converted the bank row in place, a second Wallet
        side beside the hand row."""
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 9)
        hand = _hand(client, WALLET, "50.00", 2)["id"]

        from_bank = client.get(
            "/matching/transfer-partners", params={"transaction_id": bank, "account": WALLET}
        )
        from_hand = client.get(
            "/matching/transfer-partners", params={"transaction_id": hand, "account": CHECKING}
        )

        assert from_bank.status_code == 200, from_bank.text
        assert [r["id"] for r in from_bank.json()["rows"]] == [hand]
        assert from_bank.json()["rows"][0]["days_apart"] == 7
        assert from_hand.status_code == 200, from_hand.text
        assert [r["id"] for r in from_hand.json()["rows"]] == [bank]
        assert _confirm(client, bank, hand).status_code == 200
        _rebuild()
        assert _stored_balance(client, wallet[WALLET]) == Decimal("50.00")

    def test_the_picker_offers_an_open_hand_entry(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 9)
        entry = _hand(client, SAVINGS, "50.00", 2, status="expected")["id"]

        resp = client.get(
            "/matching/transfer-partners", params={"transaction_id": bank, "account": SAVINGS}
        )

        assert [r["id"] for r in resp.json()["rows"]] == [entry]

    def test_an_open_entry_is_offered_no_other_open_entry(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _connect(CHECKING, SAVINGS)
        out = _hand(client, CHECKING, "-80.00", 2, status="expected")["id"]
        _hand(client, SAVINGS, "80.00", 2, status="expected")

        resp = client.get(
            "/matching/transfer-partners", params={"transaction_id": out, "account": SAVINGS}
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["rows"] == []

    def test_inside_the_window_transfer_to_merges_with_the_hand_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """A regression pin: the explicit conversion took a pending or posted
        hand row inside the window already."""
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2)["id"]

        resp = client.patch(f"/transactions/{bank}", json={"category": f"[{WALLET}]"})

        assert resp.status_code == 200, resp.text
        assert _row(migrated_engine, hand)[0] == "void"
        _rebuild()
        assert _stored_balance(client, wallet[WALLET]) == Decimal("50.00")

    def test_inside_the_window_transfer_to_merges_with_an_open_entry(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        entry = _hand(client, SAVINGS, "50.00", 2, status="expected")["id"]

        resp = client.patch(f"/transactions/{bank}", json={"category": f"[{SAVINGS}]"})

        assert resp.status_code == 200, resp.text
        assert _row(migrated_engine, entry) == ("void", live_revision_id(resp.json()["id"]))
        assert resp.json()["status"] == "pending"

    def test_a_machine_answer_never_makes_a_side_beside_a_hand_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """A categorize rule answering [Wallet] for the bank row: the only
        counterpart is the person's own row, which the machine never takes,
        so the answer waits as the pair's card instead of a second side."""
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2)["id"]
        _categorize_rule(client, "web debit", f"[{WALLET}]")

        _categorize_pass()

        assert _row(migrated_engine, bank)[0] == "posted"
        assert _row(migrated_engine, hand)[0] == "posted"
        _pass()
        assert len(_cards(client, "open")) == 1
        _rebuild()
        assert _stored_balance(client, wallet[WALLET]) == Decimal("50.00")


class TestLinkingOnItsOwn:
    def test_a_name_signal_never_links_a_hand_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post(
            "/categories",
            json={
                "name": "Uncategorized",
                "type": "category_income",
                "path": "income.uncategorized",
            },
        )
        assert resp.status_code == 201, resp.text
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3, payee="ONLINE TRANSFER")
        hand = _hand(client, WALLET, "50.00", 2, category="income.uncategorized")["id"]

        stats = _pass()

        assert stats["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, bank) is None
        assert _row(migrated_engine, hand)[0] == "posted"
        assert len(_cards(client, "open")) == 1

    def test_an_active_rule_links_a_posted_hand_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2)["id"]
        rule_id = _wallet_rule(client, wallet)

        # The activation links its confirmed count at once (decision 241).
        assert _activate(client, rule_id) == 1
        assert _pass()["transfers_auto_linked"] == 0

        merged = _merged_into(migrated_engine, bank)
        assert merged is not None
        assert _row(migrated_engine, hand) == ("void", merged)
        from sqlalchemy import select

        from purser.models import Event

        with purser.db.get_sessionmaker()() as session:
            (event,) = session.execute(
                select(Event).where(
                    Event.type == "transfer.auto_linked", Event.entity_id == uuid.UUID(merged)
                )
            ).scalars()
            assert event.payload["signal"] == f"rule:{rule_id}"

    def test_a_rule_does_not_link_under_recommend(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        # Active before the rows arrive: a confirmed activation would link
        # its count at once, whatever the option (decision 241).
        _recommend(client)
        _turn_on(client, _wallet_rule(client, wallet))
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        _hand(client, WALLET, "50.00", 2)

        assert _pass()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, bank) is None
        assert len(_cards(client, "open")) == 1

    def test_a_rule_does_not_link_a_row_with_a_second_fit(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Under "Match on its own when certain": the bank row fits two hand
        rows, so which one is the person's to say (decision 205)."""
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        _hand(client, WALLET, "50.00", 2)
        _hand(client, WALLET, "50.00", 4)
        assert _turn_on(client, _wallet_rule(client, wallet)) == 0

        assert _pass()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, bank) is None
        assert len(_cards(client, "open")) == 2

    @pytest.mark.parametrize("status", ["pending", "expected"])
    def test_a_rule_never_links_a_pending_or_expected_hand_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine, status: str
    ) -> None:
        _connect(WALLET)
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2, status=status)["id"]
        assert _turn_on(client, _wallet_rule(client, wallet)) == 0

        assert _pass()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, bank) is None
        assert (bank, hand) in _pairs(client)

    def test_an_open_entry_is_a_rival_in_the_projection_and_the_pass(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """An open entry on another account is a second fit, in the plan and
        in its mirrors: the activation count and the machine answer."""
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-100.00", 3, payee="ZELLE 4411")
        _hand(client, WALLET, "100.00", 2)
        _hand(client, SAVINGS, "100.00", 2, status="expected")

        assert _turn_on(client, _wallet_rule(client, wallet)) == 0
        assert _pass()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, bank) is None

    def test_a_payee_scoped_count_sees_an_open_entry_as_a_rival(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """``rules.project_draft`` (a link's rule count, decision 241) plans
        over the rows of the pair's amounts: an open entry on another
        account is among them, as it is in the plan."""
        from purser import rules

        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-100.00", 3, payee="ZELLE 4411")
        _hand(client, WALLET, "100.00", 2)
        with migrated_engine.connect() as conn:
            payee_id = conn.execute(
                text("SELECT payee_id FROM transactions WHERE id = :id"), {"id": bank}
            ).scalar_one()

        def count() -> int:
            with purser.db.get_sessionmaker()() as session:
                group = rules.payee_scope_group(session, payee_id)
                candidate = rules.DeclaredPair(
                    rule_id=uuid.uuid4(),
                    accounts=frozenset({uuid.UUID(wallet[CHECKING]), uuid.UUID(wallet[WALLET])}),
                    amount_exact=None,
                    effective_from=None,
                    window_days=rules.effective_window_days(None),
                    payees=group,
                )
                return rules.project_draft(session, candidate, seeds=group)

        assert count() == 1
        _hand(client, SAVINGS, "100.00", 2, status="expected")
        assert count() == 0

    def test_a_machine_answer_sees_an_open_entry_as_another_fit(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """A categorize rule answers [Savings] for the Checking row. Savings
        has a bank row inside the window and an open entry inside it too (6
        days from that bank row, so it is not the entry's own): two fits,
        so the machine's answer is no answer (``_other_fits``)."""
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-100.00", 5)
        other = _bank(client, migrated_engine, SAVINGS, "100.00", 4, payee="DEPOSIT 7731")
        _hand(client, SAVINGS, "100.00", 10, status="expected")
        _categorize_rule(client, "web debit", f"[{SAVINGS}]")

        _categorize_pass()

        assert _row(migrated_engine, bank) == ("posted", None)
        assert _row(migrated_engine, other) == ("posted", None)

    def test_an_entry_beside_its_own_bank_row_is_no_rival(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Review: an open entry whose own bank row is here is represented by
        it, so the bank pair links on its name signal at import as before,
        and the entry waits for the matcher as before."""
        _connect(WALLET)
        bank = _bank(client, migrated_engine, CHECKING, "-200.00", 2, payee="WALLET XFER")
        entry = _hand(client, WALLET, "200.00", 2, status="expected")["id"]
        arrived = _bank(client, migrated_engine, WALLET, "200.00", 1)

        assert not any(entry in pair for pair in _pairs(client))
        assert _pass()["transfers_auto_linked"] == 1
        merged = _merged_into(migrated_engine, bank)
        assert merged is not None
        assert _row(migrated_engine, arrived) == ("void", merged)
        assert _row(migrated_engine, entry) == ("pending", None)
        _rebuild()
        assert _stored_balance(client, wallet[WALLET]) == Decimal("400.00")

    def test_an_entry_the_matcher_settled_gets_no_card_and_counts_once(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import matching

        _connect(WALLET)
        _bank(client, migrated_engine, CHECKING, "-200.00", 2, payee="EXAMPLE BANK DEBIT")
        entry = _hand(client, WALLET, "200.00", 2, status="expected")["id"]
        arrived = _bank(client, migrated_engine, WALLET, "200.00", 1)
        with purser.db.get_sessionmaker()() as session:
            matching.run_matching(session)
            session.commit()

        assert _row(migrated_engine, entry)[0] == "void"
        assert _row(migrated_engine, arrived)[0] == "posted"
        _pass()
        assert not any(entry in c["draft"].values() for c in _cards(client))
        _rebuild()
        assert _stored_balance(client, wallet[WALLET]) == Decimal("200.00")


class TestWaitingSides:
    def test_a_fed_side_merged_from_a_hand_row_takes_its_bank_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Decision 5 of the brief: the hand row's side keeps waiting for its
        own bank row, which joins it instead of becoming a duplicate."""
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-75.00", 3)
        pending = _hand(client, SAVINGS, "75.00", 3, status="pending")["id"]
        resp = _confirm(client, bank, pending)
        assert resp.status_code == 200, resp.text
        transfer = resp.json()["merged_transaction_id"]

        arrived = _bank(client, migrated_engine, SAVINGS, "75.00", 2)
        _pass()

        revision = live_revision_id(transfer)
        assert _row(migrated_engine, arrived) == ("void", revision)
        assert _row(migrated_engine, revision)[0] == "posted"
        _rebuild()
        assert _stored_balance(client, wallet[SAVINGS]) == Decimal("75.00")

    def test_under_recommend_the_join_to_a_pending_merge_is_a_card(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """The merge of a pending hand row is pending, and a pending transfer
        with a linked original was never carded: the bank row stayed beside
        it, the money counted twice."""
        _connect(SAVINGS)
        _recommend(client)
        bank = _bank(client, migrated_engine, CHECKING, "-75.00", 3)
        entry = _hand(client, SAVINGS, "75.00", 3, status="expected")["id"]
        transfer = _confirm(client, bank, entry).json()["merged_transaction_id"]
        arrived = _bank(client, migrated_engine, SAVINGS, "75.00", 2)

        _pass()
        (card,) = [c for c in _cards(client, "open") if arrived in c["draft"].values()]
        assert _decide(client, card["id"], decision="accept").status_code == 200

        assert _row(migrated_engine, arrived) == ("void", live_revision_id(transfer))
        _rebuild()
        assert _stored_balance(client, wallet[SAVINGS]) == Decimal("75.00")

    def test_a_side_takes_one_hand_row_and_still_its_bank_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Review B1: a side a hand row filled is still unbacked (a manual
        original never backs), so a second hand row joined it too and the
        money was counted once for two rows. Only a bank row joins it now."""
        bank = _bank(client, migrated_engine, CHECKING, "-100.00", 5)
        resp = client.patch(f"/transactions/{bank}", json={"category": f"[{WALLET}]"})
        transfer = resp.json()["id"]
        first = _hand(client, WALLET, "100.00", 5)["id"]
        assert _confirm(client, transfer, first).status_code == 200
        second = _hand(client, WALLET, "100.00", 3)

        assert second["transfer_candidates"] == []
        refused = _confirm(client, transfer, second["id"])
        assert refused.status_code == 422, refused.text
        # The explicit '[account]' absorb no longer takes it either.
        converted = client.patch(
            f"/transactions/{second['id']}", json={"category": f"[{CHECKING}]"}
        )
        assert converted.status_code == 200, converted.text
        assert converted.json()["id"] != transfer

        # A bank row still fits the side the hand row filled (decision 196).
        arrived = _bank(client, migrated_engine, WALLET, "100.00", 4)
        assert (transfer, arrived) in _pairs(client)


class TestUnlinkAndReject:
    def test_an_unlinked_open_entry_keeps_the_day_it_was_entered(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _connect(SAVINGS)
        bank = _bank(client, migrated_engine, CHECKING, "-75.00", 3)
        entry = _hand(client, SAVINGS, "75.00", 3, status="expected")["id"]
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE transactions SET entered_on = :d WHERE id = :id"),
                {"d": _ago(4), "id": entry},
            )
        merged = _confirm(client, bank, entry).json()["merged_transaction_id"]

        resp = client.post(f"/transactions/{merged}/unlink-transfer")

        assert resp.status_code == 200, resp.text
        with migrated_engine.connect() as conn:
            (entered,) = conn.execute(
                text(
                    "SELECT entered_on FROM transactions"
                    " WHERE id = ANY(:ids) AND status = 'pending'"
                ),
                {"ids": [uuid.UUID(live_revision_id(i)) for i in resp.json()["resurrected_ids"]]},
            ).scalars()
        assert entered == _ago(4)

    def test_an_unlinked_hand_pair_stays_apart_and_the_row_pairs_again(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2)["id"]
        merged = _confirm(client, bank, hand).json()["merged_transaction_id"]
        resp = client.post(f"/transactions/{merged}/unlink-transfer")
        assert resp.status_code == 200, resp.text
        clones = set(map(str, resp.json()["resurrected_ids"]))
        later = _bank(client, migrated_engine, CHECKING, "-50.00", 1)

        pairs = _pairs(client)
        (hand_clone,) = [c for c in clones if any(c in pair for pair in pairs)]
        assert (later, hand_clone) in pairs
        assert not any(
            c in pair and hand_clone in pair for pair in pairs for c in clones - {hand_clone}
        )

    def test_not_a_transfer_is_remembered_for_a_hand_pair(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        hand = _hand(client, WALLET, "50.00", 2)["id"]

        assert _not_a_transfer(client, bank, hand).status_code == 200
        assert _turn_on(client, _wallet_rule(client, wallet)) == 0

        assert (bank, hand) not in _pairs(client)
        assert _pass()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, bank) is None


class TestTheSaveAnswer:
    def test_a_failing_hint_never_fails_the_save(
        self,
        wallet: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from purser import transfers

        def broken(*args: Any, **kwargs: Any) -> list[Any]:
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(transfers, "save_candidates", broken)

        saved = _hand(client, WALLET, "50.00", 2)

        assert saved["transfer_candidates"] == []
        assert _row(migrated_engine, saved["id"])[0] == "posted"

    def test_a_create_answers_its_candidates_nearest_first(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        far = _bank(client, migrated_engine, CHECKING, "-50.00", 8)
        near = _bank(client, migrated_engine, CHECKING, "-50.00", 3)

        saved = _hand(client, WALLET, "50.00", 2)

        found = saved["transfer_candidates"]
        assert [c["transaction_id"] for c in found] == [near, far][: len(found)]
        assert found[0] == {
            "outgoing_id": near,
            "incoming_id": saved["id"],
            "transaction_id": near,
            "account_path": CHECKING,
            "account_name": "Everyday",
            "date": _ago(3).isoformat(),
            "days_apart": 1,
        }

    def test_an_edit_answers_for_the_row_it_names(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        hand = _hand(client, WALLET, "50.00", 2)["id"]
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)

        resp = client.patch(f"/transactions/{hand}", json={"payee": "cash from checking"})

        assert resp.status_code == 200, resp.text
        current = resp.json()["id"]
        assert current == hand and live_revision_id(hand) != hand
        assert [
            (c["outgoing_id"], c["incoming_id"]) for c in resp.json()["transfer_candidates"]
        ] == [(bank, current)]

    def test_the_answer_is_the_list_s_pairs_for_the_row(
        self, wallet: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Narrowed to one amount, the pairing is the whole history's."""
        for days in (1, 3, 6, 9, 12):
            _bank(client, migrated_engine, CHECKING, "-50.00", days)
        for days in (2, 7):
            _hand(client, WALLET, "50.00", days)
        _bank(client, migrated_engine, CHECKING, "-20.00", 2)
        saved = _hand(client, WALLET, "50.00", 4)

        listed = {
            (c["outgoing_id"], c["incoming_id"]): c["date_gap_days"]
            for c in _candidates(client)
            if saved["id"] in (c["outgoing_id"], c["incoming_id"])
        }
        answered = {(c["outgoing_id"], c["incoming_id"]) for c in saved["transfer_candidates"]}
        assert len(listed) == 4  # the window's every fit and the band's one partner
        assert answered <= set(listed)
        assert sorted(listed[pair] for pair in answered) == sorted(listed.values())[:3]

    def test_mcp_create_transaction_carries_candidates_only_when_there_are_any(
        self,
        wallet: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        live_server: LiveServer,
    ) -> None:
        bank = _bank(client, migrated_engine, CHECKING, "-50.00", 3)
        token = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        assert token.status_code == 201, token.text

        paired, alone = _mcp_call(
            live_server.url,
            token.json()["token"],
            [
                (
                    "create_transaction",
                    {
                        "account": WALLET,
                        "category": GIFTS,
                        "amount": "50.00",
                        "date_": _ago(2).isoformat(),
                    },
                ),
                (
                    "create_transaction",
                    {
                        "account": WALLET,
                        "category": GIFTS,
                        "amount": "12.00",
                        "date_": _ago(2).isoformat(),
                    },
                ),
            ],
        )

        assert paired["transfer_candidates"] == [
            {
                "outgoing_id": bank,
                "incoming_id": paired["id"],
                "account": CHECKING,
                "date": _ago(3).isoformat(),
                "days_apart": 1,
            }
        ]
        assert "transfer_candidates" not in alone


class TestConfirmAndUnlinkProperty:
    @settings(
        max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(
        cents=st.integers(min_value=1, max_value=99_999_999),
        status=st.sampled_from(["expected", "pending", "posted"]),
        gap=st.integers(min_value=0, max_value=5),
    )
    def test_a_hand_pair_merges_balanced_and_unlinks_to_what_it_was(
        self,
        wallet: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        cents: int,
        status: str,
        gap: int,
    ) -> None:
        _connect(SAVINGS)
        amount = Decimal(cents).scaleb(-2)
        _rebuild()
        before = {p: _stored_balance(client, wallet[p]) for p in (CHECKING, SAVINGS)}
        bank = _bank(client, migrated_engine, CHECKING, f"-{amount}", 2 + gap)
        hand = _hand(client, SAVINGS, str(amount), 2, status=status)["id"]
        _rebuild()
        apart = {p: _stored_balance(client, wallet[p]) for p in (CHECKING, SAVINGS)}

        resp = _confirm(client, bank, hand)

        assert resp.status_code == 200, resp.text
        merged = resp.json()["merged_transaction_id"]
        _rebuild()
        assert _stored_balance(client, wallet[CHECKING]) == before[CHECKING] - amount
        assert _stored_balance(client, wallet[SAVINGS]) == before[SAVINGS] + amount
        with migrated_engine.connect() as conn:
            unbalanced = conn.execute(
                text(
                    "SELECT count(*) FROM (SELECT transaction_id, currency FROM postings"
                    " GROUP BY transaction_id, currency HAVING sum(amount) <> 0) AS bad"
                )
            ).scalar_one()
        assert unbalanced == 0

        undone = client.post(f"/transactions/{merged}/unlink-transfer")
        assert undone.status_code == 200, undone.text
        restored = undone.json()["resurrected_ids"]
        assert set(restored) == {bank, hand}
        _rebuild()
        assert {p: _stored_balance(client, wallet[p]) for p in (CHECKING, SAVINGS)} == apart
        with migrated_engine.connect() as conn:
            statuses = set(
                conn.execute(
                    text("SELECT status FROM transactions WHERE id = ANY(:ids)"),
                    {"ids": [uuid.UUID(live_revision_id(i)) for i in restored]},
                ).scalars()
            )
        assert statuses == {"posted", "pending" if status == "expected" else status}
        # Clean for the next example: the rows of this one leave the ledger's books.
        for tx_id in restored:
            client.post(f"/transactions/{tx_id}/void", json={"reason": "other", "note": "test"})
