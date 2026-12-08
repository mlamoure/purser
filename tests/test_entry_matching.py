"""One-off entries match the bank by exact amount and date (issue #1186,
DESIGN decision 222).

An expected row no schedule made (a hand entry of a person or an agent, an
uncleared imported row) is not scored. It fits a bank row on its account of
exactly its signed amount whose date is inside the household's entry match
window (``entry_match_days``, 0 to 14, default 5); the payee plays no part.
The only fit both ways is certain: settled under ``auto_match =
when_certain``, proposed with ``recommend`` otherwise. Anything else that
fits is a review (``ambiguous``), never settled on its own. The late rule's
grace for a hand entry follows the window.

Synthetic data only; dates come from the pinned clock (#533).
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from tests.conftest import ADMIN_SETUP, reset_db, today
from tests.test_auto_match import _recommend
from tests.test_hand_entry_settlement import (
    CHECKING,
    SAVINGS,
    UTILITIES,
    _connect,
    _detail,
    _entry,
    _feed,
    _seed,
    _session,
)
from tests.test_matching import _imported

# The bank's text for the purchase: nothing like what the person typed.
BANK_TEXT = "SQ *0042 PURCHASE SPRINGFIELD"


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed(admin_client)


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/matching/run")
    assert resp.status_code == 200, resp.text
    stats: dict[str, int] = resp.json()
    return stats


def _matches(expected_id: str) -> list[dict[str, Any]]:
    """Every match row of an expected, oldest first."""
    with _session() as session:
        rows = session.execute(
            text(
                "SELECT id::text, posted_id::text, state, review_reason, score, variance, "
                "auto_rule FROM matches WHERE expected_id = :e ORDER BY created_at, id"
            ),
            {"e": expected_id},
        ).mappings()
        return [dict(r) for r in rows]


def _live(expected_id: str) -> dict[str, Any] | None:
    live = [m for m in _matches(expected_id) if m["state"] in ("proposed", "confirmed")]
    assert len(live) <= 1
    return live[0] if live else None


def _match_cards(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "match", "status": "open"})
    assert resp.status_code == 200, resp.text
    cards: list[dict[str, Any]] = resp.json()
    return cards


def _window(client: TestClient, days: int) -> None:
    resp = client.put("/config", json={"entry_match_days": days})
    assert resp.status_code == 200, resp.text
    assert resp.json()["values"]["entry_match_days"] == days


class TestTheOnlyFitBothWays:
    def test_it_settles_on_its_own_whatever_the_bank_calls_it(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-3)
        bank = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (1, 0, 0)
        detail = _detail(client, entry)
        assert (detail["status"], detail["superseded_by"]) == ("void", bank)
        match = _live(entry)
        assert match is not None
        assert (match["state"], match["posted_id"], match["review_reason"]) == (
            "confirmed",
            bank,
            None,
        )
        # Nothing was weighed: no variance, no rule.
        assert (match["variance"], match["auto_rule"]) == (Decimal(0), None)
        assert _match_cards(client) == []

    def test_an_entry_with_no_payee_settles(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client, amount="-21.00", payee=None, days=-1)
        bank = _feed(amount="-21.00", payee=BANK_TEXT)
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == bank

    def test_a_bank_row_with_no_payee_settles_it(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client, amount="-21.00", payee="Corner Cafe")
        bank = _feed(amount="-21.00", payee=None)
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == bank

    def test_under_recommend_it_is_proposed_saying_so(
        self, seeded: None, client: TestClient
    ) -> None:
        _recommend(client)
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-1)
        bank = _feed(amount="-21.00", payee=BANK_TEXT)

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1)
        match = _live(entry)
        assert match is not None
        assert (match["state"], match["posted_id"], match["review_reason"]) == (
            "proposed",
            bank,
            "recommend",
        )
        assert _detail(client, entry)["status"] == "expected"
        # A second pass leaves the recommendation where it is.
        assert _run(client)["proposed"] == 0
        resp = client.post(f"/matching/{match['id']}/confirm")
        assert resp.status_code == 200, resp.text
        assert _detail(client, entry)["superseded_by"] == bank

    def test_an_uncleared_imported_row_follows_the_same_rule(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        check = _imported(
            client,
            migrated_engine,
            CHECKING,
            "-120.00",
            today() - timedelta(days=4),
            payee="CHECK 1042",
            status="expected",
        )
        bank = _feed(amount="-120.00", payee="CHECK PAID", days_ago=0)
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, check)["superseded_by"] == bank


class TestAnythingElseIsAReview:
    def test_a_different_amount_is_no_match_and_no_card(
        self, seeded: None, client: TestClient
    ) -> None:
        """The same payee on the same day at another amount: the old score
        proposed or settled it; the rule does neither."""
        entry = _entry(client, amount="-21.00", payee="City Power Co")
        _feed(amount="-21.50", payee="CITY POWER CO")

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (0, 0, 1)
        assert _matches(entry) == []
        assert _match_cards(client) == []
        assert _detail(client, entry)["status"] == "expected"

    def test_the_opposite_sign_is_no_match(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client, amount="-21.00", payee="City Power Co")
        _feed(amount="21.00", payee="CITY POWER CO", category="expenses.uncategorized")
        assert _run(client)["unmatched"] == 1
        assert _matches(entry) == []

    def test_two_rows_for_one_entry_are_a_card_on_the_nearest(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
        far = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=0)
        near = _feed(amount="-21.00", payee="CORNER CAFE", days_ago=1)

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1)
        match = _live(entry)
        assert match is not None
        assert (match["state"], match["posted_id"], match["review_reason"]) == (
            "proposed",
            near,
            "ambiguous",
        )
        assert len(_match_cards(client)) == 1
        # Never settled on its own, however many passes run.
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
        assert _detail(client, entry)["status"] == "expected"

        # The person says it is not that row: the rejection is remembered,
        # the other row is the only fit left, and it settles.
        resp = client.post(f"/matching/{match['id']}/reject")
        assert resp.status_code == 200, resp.text
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == far

    def test_two_entries_for_one_row_are_a_card_and_a_second_row_makes_a_second_card(
        self, seeded: None, client: TestClient
    ) -> None:
        first = _entry(client, amount="-21.00", payee="Corner Cafe", days=-1)
        second = _entry(client, amount="-21.00", payee="Corner Cafe", days=0)
        row = _feed(amount="-21.00", payee=BANK_TEXT)

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (0, 1, 1)
        match = _live(first)
        assert match is not None
        assert (match["posted_id"], match["review_reason"]) == (row, "ambiguous")
        assert _live(second) is None

        # The second purchase's row arrives. The first entry's proposal took
        # one row out of the pool, which does not make the other row the
        # second entry's for certain: the first entry could claim it too.
        other = _feed(amount="-21.00", payee=BANK_TEXT)
        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 1)
        match = _live(second)
        assert match is not None
        assert (match["state"], match["posted_id"], match["review_reason"]) == (
            "proposed",
            other,
            "ambiguous",
        )
        assert _detail(client, first)["status"] == "expected"

    @pytest.mark.parametrize("recommend", [False, True])
    def test_two_identical_purchases_are_two_cards_until_a_person_decides_one(
        self, seeded: None, client: TestClient, recommend: bool
    ) -> None:
        """Two entries of 21.00 and two bank rows of 21.00: which purchase is
        which row is the person's to say (each entry's category lands on the
        row it settles against). Nothing settles by elimination, however
        many passes run; once a person confirms one pair, the other entry is
        the only claimant of the only row left."""
        if recommend:
            _recommend(client)
        first = _entry(client, amount="-21.00", payee="Corner Cafe", days=-2)
        second = _entry(client, amount="-21.00", payee="Book Shop", days=-1)
        rows = {
            _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1),
            _feed(amount="-21.00", payee=BANK_TEXT, days_ago=0),
        }

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (0, 2), stats
        cards = {entry: _live(entry) for entry in (first, second)}
        assert all(m is not None and m["state"] == "proposed" for m in cards.values())
        assert {m["review_reason"] for m in cards.values() if m} == {"ambiguous"}
        assert {m["posted_id"] for m in cards.values() if m} == rows
        assert len(_match_cards(client)) == 2
        # Stable: more passes decide nothing and write nothing.
        before = (_matches(first), _matches(second))
        for _ in range(3):
            stats = _run(client)
            assert (stats["auto_matched"], stats["proposed"]) == (0, 0), stats
        assert (_matches(first), _matches(second)) == before

        # The person says which row the first purchase is.
        mine = cards[first]
        assert mine is not None
        resp = client.post(f"/matching/{mine['id']}/confirm")
        assert resp.status_code == 200, resp.text
        assert _detail(client, first)["superseded_by"] == mine["posted_id"]

        _run(client)
        left = _live(second)
        assert left is not None and left["posted_id"] == (rows - {mine["posted_id"]}).pop()
        if recommend:
            # Held for approval, as every match is: still the same card.
            assert left["state"] == "proposed"
            assert _detail(client, second)["status"] == "expected"
        else:
            assert left["state"] == "confirmed"
            assert _detail(client, second)["superseded_by"] == left["posted_id"]

    def test_a_rival_whose_card_was_rejected_no_longer_contests_the_row(
        self, seeded: None, client: TestClient
    ) -> None:
        """Rejection memory still counts: the person said the row is not the
        first entry's, so the second entry is its only claimant."""
        first = _entry(client, amount="-21.00", payee="Corner Cafe", days=-1)
        second = _entry(client, amount="-21.00", payee="Book Shop", days=0)
        row = _feed(amount="-21.00", payee=BANK_TEXT)
        _run(client)
        card = _live(first)
        assert card is not None and card["posted_id"] == row
        assert client.post(f"/matching/{card['id']}/reject").status_code == 200

        assert _run(client)["auto_matched"] == 1
        assert _detail(client, second)["superseded_by"] == row
        assert _detail(client, first)["status"] == "expected"

    def test_a_rival_holding_a_returned_card_elsewhere_still_contests(
        self, seeded: None, client: TestClient
    ) -> None:
        """A pair a person sent back to review is theirs: the matcher never
        settles or moves it, and its entry is still open, so it still could
        be the purchase behind a second row of that amount."""
        first = _entry(client, amount="-21.00", payee="Corner Cafe", days=-1)
        row = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=1)
        assert _run(client)["auto_matched"] == 1
        settled = _live(first)
        assert settled is not None
        resp = client.post(f"/matching/{settled['id']}/review")
        assert resp.status_code == 200, resp.text
        reopened = next(
            r["transaction_id"]
            for r in client.get("/matching/unmatched", params={"direction": "expected"}).json()
            if r["proposed_posted_id"] == row
        )
        returned = _live(reopened)
        assert returned is not None and returned["review_reason"] == "returned"

        second = _entry(client, amount="-21.00", payee="Book Shop", days=0)
        other = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=0)
        for _ in range(2):
            _run(client)
        kept = _live(reopened)
        assert kept is not None
        assert (kept["id"], kept["state"], kept["posted_id"]) == (returned["id"], "proposed", row)
        card = _live(second)
        assert card is not None
        assert (card["state"], card["posted_id"], card["review_reason"]) == (
            "proposed",
            other,
            "ambiguous",
        )

    @pytest.mark.parametrize("entry_days", [-1, 1])
    def test_a_schedules_occurrence_claiming_the_row_makes_it_a_card(
        self, seeded: None, client: TestClient, entry_days: int
    ) -> None:
        """Whichever of the two the pass decides first (the earlier dated),
        the row is one question for a person and nothing settles."""
        schedule = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "category": UTILITIES,
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": "-40.00",
                "payee": "Water Works",
            },
        )
        assert schedule.status_code == 201, schedule.text
        occurrence = client.get(f"/schedules/{schedule.json()['id']}").json()["instances"][0]
        assert occurrence["date"] == today().isoformat()
        entry = _entry(client, amount="-40.00", payee="Garden Shop", days=entry_days)
        row = _feed(amount="-40.00", payee="WATER WORKS")

        stats = _run(client)
        assert (stats["auto_matched"], stats["rule_confirmed"], stats["proposed"]) == (0, 0, 1)
        holder, other = (
            (entry, occurrence["transaction_id"])
            if entry_days < 0
            else (occurrence["transaction_id"], entry)
        )
        match = _live(holder)
        assert match is not None
        assert (match["state"], match["posted_id"], match["review_reason"]) == (
            "proposed",
            row,
            "ambiguous",
        )
        assert _live(other) is None
        stats = _run(client)
        assert (stats["auto_matched"], stats["rule_confirmed"]) == (0, 0)

    def test_rejecting_the_entrys_card_does_not_ask_the_same_of_the_bill(
        self, seeded: None, client: TestClient
    ) -> None:
        """A scheduled bill and a hand entry both claim one row and the entry
        holds the card. The person rejects it: the row is not the entry's,
        so the bill is decided as if the entry were not there."""
        schedule = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "category": UTILITIES,
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": "-40.00",
                "payee": "Water Works",
            },
        )
        assert schedule.status_code == 201, schedule.text
        occurrence = client.get(f"/schedules/{schedule.json()['id']}").json()["instances"][0]
        entry = _entry(client, amount="-40.00", payee="Garden Shop", days=-1)
        row = _feed(amount="-40.00", payee="WATER WORKS")
        assert _run(client)["proposed"] == 1
        card = _live(entry)
        assert card is not None and card["review_reason"] == "ambiguous"
        assert client.post(f"/matching/{card['id']}/reject").status_code == 200

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (1, 0), stats
        match = _live(occurrence["transaction_id"])
        assert match is not None
        assert (match["state"], match["posted_id"], match["review_reason"]) == (
            "confirmed",
            row,
            None,
        )
        assert _detail(client, entry)["status"] == "expected"

    def test_a_person_can_still_match_any_two_rows(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client, amount="-21.00", payee="Corner Cafe")
        bank = _feed(amount="-23.50", payee=BANK_TEXT)
        assert _run(client)["unmatched"] == 1
        resp = client.post("/matching/match", json={"expected_id": entry, "posted_id": bank})
        assert resp.status_code == 200, resp.text
        assert _detail(client, entry)["superseded_by"] == bank
        match = _live(entry)
        assert match is not None and match["variance"] == Decimal("-2.50")


class TestATwoLegBankRow:
    """The pool holds live transfers so that an expected transfer settles
    against the merge. For a flat entry (a purchase with a category) a
    transfer of its amount is no fit at all: not certain, and not a card."""

    RESERVE = "assets.reserve"

    def _merged(self, client: TestClient, engine: Engine, to: str = SAVINGS) -> str:
        """Two bank rows of 200.00, out of checking and into ``to``, linked
        into one transfer by a person; the transfer's id."""
        out_row = _imported(client, engine, CHECKING, "-200.00", today(), payee="ONLINE XFER")
        in_row = _imported(client, engine, to, "200.00", today(), payee="ONLINE XFER")
        resp = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": out_row, "incoming_id": in_row}
        )
        assert resp.status_code == 200, resp.text
        return str(resp.json()["merged_transaction_id"])

    def _transfer_entry(self, client: TestClient) -> str:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "200.00",
                "date": today().isoformat(),
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    def test_a_flat_entry_never_matches_a_transfer_of_its_amount(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        merged = self._merged(client, migrated_engine)
        entry = _entry(client, amount="-200.00", payee="Garden Shop")

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (0, 0, 1)
        assert _matches(entry) == []
        assert _match_cards(client) == []
        # A person's explicit match still pairs them.
        resp = client.post("/matching/match", json={"expected_id": entry, "posted_id": merged})
        assert resp.status_code == 200, resp.text
        assert _detail(client, entry)["superseded_by"] == merged

    def test_a_flat_entry_never_matches_a_transfer_typed_by_hand(
        self, seeded: None, client: TestClient
    ) -> None:
        """The pending transfer decision 223 records is a two-leg row too."""
        typed = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "200.00",
                "date": today().isoformat(),
                "status": "pending",
            },
        )
        assert typed.status_code == 201, typed.text
        entry = _entry(client, amount="-200.00", payee="Garden Shop")
        assert _run(client)["unmatched"] == 1
        assert _matches(entry) == []

    def test_a_transfer_entry_settles_against_the_merge_of_its_two_accounts(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        merged = self._merged(client, migrated_engine)
        entry = self._transfer_entry(client)
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == merged

    def test_a_transfer_entry_never_matches_a_transfer_to_another_account(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post(
            "/accounts", json={"name": "Reserve", "type": "savings", "path": self.RESERVE}
        )
        assert resp.status_code == 201, resp.text
        self._merged(client, migrated_engine, to=self.RESERVE)
        entry = self._transfer_entry(client)

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (0, 0, 1)
        assert _matches(entry) == []
        assert _match_cards(client) == []

    def test_a_transfer_entry_still_settles_against_one_sides_bank_row(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = self._transfer_entry(client)
        row = _feed(amount="-200.00", payee="ONLINE XFER")
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == row

    def test_a_flat_entry_is_no_rival_for_a_scheduled_transfers_merge(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The other direction: the merge is a scheduled transfer's row, and
        a flat entry of that amount does not make it a review."""
        schedule = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "counterparty_account": SAVINGS,
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount": "-200.00",
                "memo": "Monthly saving",
            },
        )
        assert schedule.status_code == 201, schedule.text
        occurrence = client.get(f"/schedules/{schedule.json()['id']}").json()["instances"][0]
        entry = _entry(client, amount="-200.00", payee="Garden Shop", days=-1)
        merged = self._merged(client, migrated_engine)

        stats = _run(client)
        assert (stats["auto_matched"], stats["proposed"]) == (1, 0), stats
        match = _live(occurrence["transaction_id"])
        assert match is not None
        assert (match["state"], match["posted_id"]) == ("confirmed", merged)
        assert _matches(entry) == []


class TestATransferEntryWithAFeedOnOneSide:
    """The server refuses to make an expected transfer with a bank feed on
    exactly one account, but the shape still arises: a feed connected (or
    removed) after the entry was made, a file import's uncleared transfer.
    Settled against the fed account's one-sided row, the other account would
    never get its side, so such an entry fits no one-sided bank row."""

    def _transfer_entry(self, client: TestClient) -> str:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "60.00",
                "date": today().isoformat(),
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    def test_it_does_not_settle_against_the_fed_sides_bank_row(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = self._transfer_entry(client)  # neither account has a feed yet
        _connect(CHECKING)
        row = _feed(amount="-60.00", payee="ATM WITHDRAWAL 0042")

        for _ in range(2):
            stats = _run(client)
            assert (stats["auto_matched"], stats["proposed"], stats["unmatched"]) == (0, 0, 1)
        assert _matches(entry) == []
        assert _match_cards(client) == []
        detail = _detail(client, entry)
        assert (detail["status"], detail["is_transfer"]) == ("expected", True)
        assert _detail(client, row)["status"] == "posted"
        # It stays due, and is a late bill the day after its date.
        from purser import hand_entries
        from purser.models import Transaction

        with _session() as session:
            tx = session.get(Transaction, uuid.UUID(entry))
            assert tx is not None
            assert hand_entries.is_late(tx, today() + timedelta(days=hand_entries.grace_days() + 1))
        # A person can still pair the two by hand.
        resp = client.post("/matching/match", json={"expected_id": entry, "posted_id": row})
        assert resp.status_code == 200, resp.text

    def test_with_a_feed_on_both_sides_the_first_sides_row_settles_it(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = self._transfer_entry(client)
        _connect(CHECKING, SAVINGS)
        row = _feed(amount="-60.00", payee="ONLINE XFER")
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == row

    def test_it_still_settles_against_a_transfer_between_its_two_accounts(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        entry = self._transfer_entry(client)
        _connect(CHECKING)
        out_row = _imported(client, migrated_engine, CHECKING, "-60.00", today(), payee="XFER")
        in_row = _imported(client, migrated_engine, SAVINGS, "60.00", today(), payee="XFER")
        resp = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": out_row, "incoming_id": in_row}
        )
        assert resp.status_code == 200, resp.text
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == resp.json()["merged_transaction_id"]

    def test_it_is_no_rival_for_a_flat_entrys_row(self, seeded: None, client: TestClient) -> None:
        self._transfer_entry(client)
        _connect(CHECKING)
        purchase = _entry(client, amount="-60.00", payee="Garden Shop")
        row = _feed(amount="-60.00", payee=BANK_TEXT)
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, purchase)["superseded_by"] == row


class TestTheEntryMatchWindow:
    @pytest.mark.parametrize(
        ("days", "gap", "settles"),
        [(None, 5, True), (None, 6, False), (0, 0, True), (0, 1, False), (14, 14, True)],
    )
    def test_a_bank_row_inside_the_window_settles(
        self, seeded: None, client: TestClient, days: int | None, gap: int, settles: bool
    ) -> None:
        if days is not None:
            _window(client, days)
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-gap)
        bank = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=0)
        stats = _run(client)
        assert stats["auto_matched"] == (1 if settles else 0)
        assert _detail(client, entry)["superseded_by"] == (bank if settles else None)

    def test_the_widest_window_stops_at_14_days(self, seeded: None, client: TestClient) -> None:
        _window(client, 14)
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-15)
        _feed(amount="-21.00", payee=BANK_TEXT, days_ago=0)
        assert _run(client)["unmatched"] == 1
        assert _matches(entry) == []

    def test_the_bank_row_may_be_dated_before_the_entry(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=0)
        bank = _feed(amount="-21.00", payee=BANK_TEXT, days_ago=5)
        assert _run(client)["auto_matched"] == 1
        assert _detail(client, entry)["superseded_by"] == bank

    def test_the_setting_reads_writes_and_resets(self, admin_client: TestClient) -> None:
        assert admin_client.get("/config").json()["values"]["entry_match_days"] == 5
        for days in (0, 14, 3):
            _window(admin_client, days)
            assert admin_client.get("/config").json()["values"]["entry_match_days"] == days
        reset = admin_client.delete("/config/entry_match_days")
        assert reset.status_code == 200, reset.text
        assert reset.json()["values"]["entry_match_days"] == 5

    @pytest.mark.parametrize("bad", [-1, 15, 2.5, "5", True])
    def test_a_value_out_of_range_is_refused(self, admin_client: TestClient, bad: Any) -> None:
        resp = admin_client.put("/config", json={"entry_match_days": bad})
        assert resp.status_code == 422, resp.text
        assert admin_client.get("/config").json()["values"]["entry_match_days"] == 5

    def test_a_change_is_audited_and_needs_admin(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        _window(admin_client, 9)
        with migrated_engine.connect() as conn:
            actions = (
                conn.execute(
                    text("SELECT action FROM audit_log WHERE action LIKE 'config.%' ORDER BY seq")
                )
                .scalars()
                .all()
            )
        assert actions[-1] == "config.update"
        token = admin_client.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]})
        assert token.status_code == 201, token.text
        writer = {"Authorization": f"Bearer {token.json()['token']}"}
        refused = admin_client.put("/config", json={"entry_match_days": 2}, headers=writer)
        assert refused.status_code == 403, refused.text
        assert admin_client.get("/config").json()["values"]["entry_match_days"] == 9

    def test_a_stored_value_the_api_could_not_have_written_reads_as_the_default(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import appsettings

        with migrated_engine.begin() as conn:
            conn.execute(
                text("INSERT INTO app_settings (key, value) VALUES ('entry_match_days', '99')")
            )
        appsettings.invalidate()
        assert appsettings.entry_match_days() == 5


class TestTheLateGraceFollowsTheWindow:
    """A hand entry entered after the fact waits the entry match window plus
    2 days for its bank row before it is late (an unmatched entry, #1188)."""

    def _late(self, client: TestClient) -> set[str]:
        from purser import matching

        rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        late = {r["transaction_id"] for r in rows if r["late"]}
        # An entry entered after the fact is listed as an unmatched entry,
        # never as a late bill (#1188, decision 232).
        assert {r["attention"] for r in rows if r["late"]} <= {"unmatched_entry"}
        with _session() as session:
            assert matching.late_expected_count(session) == 0
            assert matching.late_expected_count(session, entries=True) == len(late)
        return late

    def test_the_grace_is_the_window_plus_two(self, admin_client: TestClient) -> None:
        from purser import hand_entries

        assert hand_entries.grace_days() == 7
        _window(admin_client, 0)
        assert hand_entries.grace_days() == 2
        _window(admin_client, 14)
        assert hand_entries.grace_days() == 16

    @pytest.mark.parametrize(("days", "grace"), [(None, 7), (0, 2), (14, 16), (3, 5)])
    def test_an_entry_is_late_one_day_past_the_grace(
        self, seeded: None, client: TestClient, days: int | None, grace: int
    ) -> None:
        if days is not None:
            _window(client, days)
        edge = _entry(client, amount="-21.00", payee="Corner Cafe", days=-grace)
        past = _entry(client, amount="-55.00", payee="Book Shop", days=-(grace + 1))
        assert edge not in self._late(client)
        assert self._late(client) == {past}

    def test_changing_the_window_moves_which_entries_are_late(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client, amount="-21.00", payee="Corner Cafe", days=-6)
        assert self._late(client) == set()
        _window(client, 2)
        assert self._late(client) == {entry}
        _window(client, 10)
        assert self._late(client) == set()


@pytest.mark.parametrize(("bank_amount", "settles"), [("-21.00", True), ("-23.50", False)])
def test_a_proposal_made_under_the_earlier_score_is_judged_by_the_rule(
    seeded: None, client: TestClient, migrated_engine: Engine, bank_amount: str, settles: bool
) -> None:
    """An open machine proposal from before the rule: on a row of exactly
    the entry's amount it is the only fit both ways and is confirmed at the
    next pass; on a row of another amount it is no fit, and stays for a
    person to decide."""
    entry = _entry(client, amount="-21.00", payee="Corner Cafe")
    bank = _feed(amount=bank_amount, payee="CORNER CAFE 0042")
    with migrated_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO matches (expected_id, posted_id, score, variance, state,"
                " review_reason) VALUES (:e, :p, 0.6, 0, 'proposed', 'payee')"
            ),
            {"e": entry, "p": bank},
        )

    stats = _run(client)
    match = _live(entry)
    assert match is not None and match["posted_id"] == bank
    if settles:
        assert stats["auto_matched"] == 1
        assert match["state"] == "confirmed"
        assert _detail(client, entry)["superseded_by"] == bank
    else:
        assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
        assert (match["state"], match["review_reason"]) == ("proposed", "payee")
        assert _detail(client, entry)["status"] == "expected"


def test_a_proposal_is_never_made_for_a_row_a_person_rejected(
    seeded: None, client: TestClient
) -> None:
    """Rejection memory still removes the row: with its only fit rejected the
    entry has no candidate."""
    _recommend(client)
    entry = _entry(client, amount="-21.00", payee="Corner Cafe")
    _feed(amount="-21.00", payee=BANK_TEXT)
    assert _run(client)["proposed"] == 1
    match = _live(entry)
    assert match is not None
    assert client.post(f"/matching/{match['id']}/reject").status_code == 200
    stats = _run(client)
    assert (stats["proposed"], stats["unmatched"]) == (0, 1)
    assert [m["state"] for m in _matches(entry)] == ["rejected"]
    assert uuid.UUID(entry)  # the entry is still open, for the person to match or delete
    assert _detail(client, entry)["status"] == "expected"


# ---------------------------------------------------------------------------
# Whatever arrives: only exact pairs settle, and only when nothing else fits
# ---------------------------------------------------------------------------

AMOUNTS = st.sampled_from(["-21.00", "-34.00"])
ENTRIES = st.lists(st.tuples(AMOUNTS, st.integers(-3, 0)), min_size=1, max_size=3)
ROWS = st.lists(st.tuples(AMOUNTS, st.integers(0, 3)), min_size=0, max_size=3)


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(entries=ENTRIES, rows=ROWS, recommend=st.booleans())
def test_only_exact_pairs_ever_match_and_the_only_fit_both_ways_settles_at_once(
    migrated_engine: Engine,
    client: TestClient,
    entries: list[tuple[str, int]],
    rows: list[tuple[str, int]],
    recommend: bool,
) -> None:
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed(client)
    if recommend:
        _recommend(client)
    entry_ids = {
        _entry(client, amount=amount, payee=None, days=days): amount for amount, days in entries
    }
    row_ids = {
        _feed(amount=amount, payee=BANK_TEXT, days_ago=days_ago): amount
        for amount, days_ago in rows
    }
    # Every date is inside the default window of every other (at most 3 days
    # apart), so a row fits an entry exactly when the amounts are equal.
    fits_of = {e: [r for r, a in row_ids.items() if a == amount] for e, amount in entry_ids.items()}
    claims_on = {
        r: [e for e, a in entry_ids.items() if a == amount] for r, amount in row_ids.items()
    }

    first = _run(client)
    sole = [(e, rs[0]) for e, rs in fits_of.items() if len(rs) == 1 and len(claims_on[rs[0]]) == 1]
    for entry, row in sole:
        match = _live(entry)
        assert match is not None and match["posted_id"] == row
        assert (match["state"], match["review_reason"]) == (
            ("proposed", "recommend") if recommend else ("confirmed", None)
        )
    # Nothing else settles: not by elimination either, when another entry's
    # proposal has taken the only other row out of the pool.
    assert first["auto_matched"] == (0 if recommend else len(sole))

    for _ in range(3):
        _run(client)
    confirmed = 0
    for entry, amount in entry_ids.items():
        live = _live(entry)
        if not fits_of[entry]:
            assert _matches(entry) == []  # no fit: no match and no card
            continue
        if live is None:
            continue
        # A match is always a row of exactly the entry's amount.
        assert row_ids[live["posted_id"]] == amount
        assert live["variance"] == Decimal(0)
        confirmed += live["state"] == "confirmed"
    # However many passes run without a person, only the only fit both ways
    # settles, and nothing does without approval under "recommend".
    assert confirmed == (0 if recommend else len(sole))
    # No bank row holds two entries (one live match per bank row).
    held = [m["posted_id"] for e in entry_ids if (m := _live(e)) is not None]
    assert len(held) == len(set(held))
