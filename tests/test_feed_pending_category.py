"""A category set on a pending bank row survives the bank posting it (#1149,
decision 219).

When the bank posts a pending row, the posted row keeps the category a
person, an agent or the AI chose on the pending row, ahead of a rule, payee
memory and the AI: the same rule whether the bank keeps the row's identity
(#282) or re-describes it (the reconciler pairs the two). A rule's or
memory's answer on the pending is asked again, and a pending row left
uncategorized posts as before. A pending a confirmed match holds keeps the
match's own carry (decisions 69 and 177).

Synthetic data only; dates come from the pinned clock (#533). Money is
Decimal everywhere (guardrail 1).
"""

import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from tests.conftest import today
from tests.test_feed import (
    FeedHarness,
    RecordingBackend,
    _honouring_window,
    _recent_epoch,
    account_of,
    multi_payload_of,
)
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness

CHECKING = "assets.checking"
PETS = "expenses.pets"
DINING = "expenses.dining"
UNCATEGORIZED = "expenses.uncategorized"


def _pending() -> dict[str, Any]:
    """The card charge, pending (dated by the pinned clock)."""
    return {
        "id": "vet-pending",
        "posted": _recent_epoch(2),
        "amount": "-80.00",
        "description": "EXAMPLE VET 0042",
        "payee": "Example Vet",
        "pending": True,
    }


def _same_identity(pending: dict[str, Any]) -> dict[str, Any]:
    """The bank posts the row as it was: the same date, amount and
    description, so the same identity (#282)."""
    return {key: value for key, value in pending.items() if key != "pending"}


def _redescribed(pending: dict[str, Any]) -> dict[str, Any]:
    """The bank posts the row under new words a day later: a new identity
    the reconciler pairs with the pending (decision 70)."""
    return {
        **_same_identity(pending),
        "id": "vet-posted",
        "posted": _recent_epoch(1),
        "description": "EXAMPLE VET 0042 POSTED",
    }


def _masked(pending: dict[str, Any]) -> dict[str, Any]:
    """The bank posts the row as it was with its reference masked, which the
    importer reads as the same bank line (#1595, decision 44); a row
    without one posts as it was."""
    masked = str(pending["description"]).replace("0042", "XX42")
    return {**_same_identity(pending), "description": masked}


POSTED_FORMS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "same identity": _same_identity,
    "re-described": _redescribed,
    "masked reference": _masked,
}


@pytest.fixture(params=list(POSTED_FORMS), ids=list(POSTED_FORMS))
def posted_as(request: pytest.FixtureRequest) -> Callable[[dict[str, Any]], dict[str, Any]]:
    form: Callable[[dict[str, Any]], dict[str, Any]] = POSTED_FORMS[request.param]
    return form


@pytest.fixture(autouse=True)
def _reset_settings() -> Iterator[None]:
    import purser.config

    yield
    purser.config.get_settings.cache_clear()


@pytest.fixture
def feed(harness: FeedHarness) -> "Feed":
    return Feed(harness)


class Feed:
    """One bank account on a connection, served row sets one sync at a time."""

    def __init__(self, harness: FeedHarness) -> None:
        self.harness = harness
        self.client = harness.client
        for name, path in [("Pets", PETS), ("Dining", DINING)]:
            resp = self.client.post(
                "/categories", json={"name": name, "type": "category_expense", "path": path}
            )
            assert resp.status_code == 201, resp.text
        self._serve([])
        self.connection_id = harness.connect()
        harness.map_new(self.connection_id, "Demo Checking", CHECKING)

    def _serve(self, rows: list[dict[str, Any]]) -> None:
        self.harness.use_transport(
            RecordingBackend(_honouring_window(rows), backfill=False).transport()
        )

    def sync(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        self._serve(rows)
        return self.harness.sync(self.connection_id)

    def pending_id(self) -> str:
        (row,) = [
            row
            for row in self.client.get("/transactions", params={"status": "pending"}).json()[
                "items"
            ]
            if row["origin"] == "import"
        ]
        return str(row["id"])

    def categorize(self, tx_id: str, category: str) -> None:
        resp = self.client.patch(f"/transactions/{tx_id}", json={"category": category})
        assert resp.status_code == 200, resp.text

    def register(self) -> list[dict[str, Any]]:
        resp = self.client.get(
            "/transactions",
            params={"account": CHECKING, "limit": 200, "with_category_provenance": True},
        )
        assert resp.status_code == 200, resp.text
        items: list[dict[str, Any]] = resp.json()["items"]
        return items

    def only_row(self) -> dict[str, Any]:
        (row,) = self.register()
        return row

    def rule(self, payee: str, category: str) -> str:
        category_id = next(
            c["id"] for c in self.client.get("/categories").json() if c["path"] == category
        )
        resp = self.client.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": payee,
                "category_id": category_id,
                "activate": True,
            },
        )
        assert resp.status_code in (200, 201), resp.text
        return str(resp.json()["id"])


def _successor_of(feed: Feed, pending_id: str) -> str:
    detail = feed.client.get(f"/transactions/{pending_id}").json()
    assert detail["status"] == "posted"
    assert detail["id"] == pending_id
    return str(detail["id"])


class TestTheChoiceCarries:
    def test_a_person_s_category_carries_to_the_posted_row(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        feed.sync([_pending()])
        pending_id = feed.pending_id()
        feed.categorize(pending_id, PETS)

        sync = feed.sync([posted_as(_pending())])
        assert (sync["imported"], sync["voided_pendings"]) == (1, 1)
        _successor_of(feed, pending_id)
        row = feed.only_row()
        assert row["status"] == "posted"
        assert Decimal(row["amount"]) == Decimal("-80.00")
        assert (row["category_path"], row["category_source"]) == (PETS, "person")
        assert row["needs_review"] is False

        # The posted row's history says where its category came from.
        changes = feed.client.get(f"/transactions/{row['id']}/history").json()["changes"]
        carried = [c for c in changes if c["label"] == "Category kept from the pending row"]
        assert len(carried) == 1, changes
        assert carried[0]["category_source"] == "person"
        assert carried[0]["detail"] == "Pets"

    def test_an_open_proposal_does_not_stop_it(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        """Only a confirmed match decides the posted row's category through
        its own carry; a pending the matcher only proposed for a bill keeps a
        person's category when it posts."""
        resp = feed.client.post(
            "/schedules",
            json={
                "name": "City Utilities",
                "account": CHECKING,
                "rrule": "FREQ=WEEKLY",
                "amount_type": "fixed",
                "amount": "-180.00",
                "payee": "City Utilities",
            },
        )
        assert resp.status_code == 201, resp.text
        # Close payee, far-off amount, three days out: a proposal only.
        charge = {
            "id": "utility-pending",
            "posted": _recent_epoch(3),
            "amount": "-95.00",
            "description": "CITY UTILITIES PMT 0042",
            "payee": "City Utilities Pmt",
            "pending": True,
        }
        # The matching pass that follows the sync proposes (decision 237;
        # the test client runs the response's background task before it returns).
        feed.sync([charge])
        assert len(feed.client.get("/matching/proposed").json()) == 1
        feed.categorize(feed.pending_id(), PETS)

        feed.sync([posted_as(charge)])
        (row,) = [r for r in feed.register() if r["status"] == "posted"]
        assert (row["category_path"], row["category_source"]) == (PETS, "person")

    def test_a_matching_rule_does_not_override_it(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        feed.rule("Example Vet", DINING)
        feed.sync([_pending()])
        pending_id = feed.pending_id()
        assert feed.only_row()["category_path"] == DINING  # the rule's answer
        feed.categorize(pending_id, PETS)

        feed.sync([posted_as(_pending())])
        row = feed.only_row()
        assert (row["category_path"], row["category_source"]) == (PETS, "person")

    def test_a_pending_rows_source_is_listed_without_asking_for_it(self, feed: Feed) -> None:
        """The register's "Confirm category" reads a pending bank row's
        source, so the list fills it without ``with_category_provenance``
        (#1484); a posted row's waits for the flag."""
        feed.rule("Example Vet", DINING)
        feed.sync([_pending()])
        resp = feed.client.get("/transactions", params={"account": CHECKING})
        assert resp.status_code == 200, resp.text
        (row,) = resp.json()["items"]
        assert (row["status"], row["category_source"]) == ("pending", "rule")

    def test_the_next_row_of_the_payee_learns_it(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        """Payee memory (decision 212) reads posted rows: the carried
        category is the payee's latest choice on the account."""
        feed.sync([_pending()])
        feed.categorize(feed.pending_id(), PETS)
        posted = posted_as(_pending())
        feed.sync([posted])

        later = {
            "id": "vet-later",
            "posted": _recent_epoch(0),
            "amount": "-35.00",
            "description": "EXAMPLE VET 0042 FOLLOW-UP",
            "payee": "Example Vet",
        }
        feed.sync([posted, later])
        (row,) = [r for r in feed.register() if Decimal(r["amount"]) == Decimal("-35.00")]
        assert (row["category_path"], row["category_source"]) == (PETS, "deterministic")

    def test_syncing_the_same_envelope_again_writes_nothing(
        self,
        feed: Feed,
        posted_as: Callable[[dict[str, Any]], dict[str, Any]],
        migrated_engine: Engine,
    ) -> None:
        feed.sync([_pending()])
        feed.categorize(feed.pending_id(), PETS)
        posted = posted_as(_pending())
        feed.sync([posted])

        def counts() -> tuple[int, int]:
            with migrated_engine.connect() as conn:
                rows = conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar_one()
                audits = conn.execute(
                    text("SELECT COUNT(*) FROM audit_log WHERE action LIKE 'transaction.%'")
                ).scalar_one()
            return int(rows), int(audits)

        before = counts()
        again = feed.sync([posted])
        assert (again["imported"], again["voided_pendings"]) == (0, 0)
        assert counts() == before
        assert feed.only_row()["category_path"] == PETS


class TestUncategorizedPendingPostsAsToday:
    def test_a_rule_added_while_it_was_pending_categorizes_the_posted_row(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        feed.sync([_pending()])
        assert feed.only_row()["category_path"] == UNCATEGORIZED
        feed.rule("Example Vet", DINING)
        feed.sync([posted_as(_pending())])
        row = feed.only_row()
        assert (row["category_path"], row["category_source"]) == (DINING, "rule")

    def test_payee_memory_categorizes_the_posted_row(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        feed.sync([_pending()])
        resp = feed.client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": DINING,
                "amount": "-20.00",
                "date": (today() - timedelta(days=30)).isoformat(),
                "payee": "Example Vet",
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        feed.sync([posted_as(_pending())])
        (row,) = [r for r in feed.register() if Decimal(r["amount"]) == Decimal("-80.00")]
        assert (row["category_path"], row["category_source"]) == (DINING, "deterministic")

    def test_with_no_answer_it_stays_uncategorized(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        feed.sync([_pending()])
        feed.sync([posted_as(_pending())])
        row = feed.only_row()
        assert row["category_path"] == UNCATEGORIZED
        assert row["review_reason"] == "uncategorized"


def _ai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import purser.config

    monkeypatch.setenv("PURSER_AI_PROVIDER", "openai")
    monkeypatch.setenv("PURSER_AI_MODEL", "test-model")
    monkeypatch.setenv("PURSER_AI_API_KEY", "test-key")
    purser.config.get_settings.cache_clear()


class TestAMachineSetCategoryCarries:
    def test_the_ai_s_answer_on_the_pending_is_not_asked_for_again(
        self,
        feed: Feed,
        posted_as: Callable[[dict[str, Any]], dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai_env(monkeypatch)
        asked: list[dict[str, Any]] = []

        def model(request: httpx.Request) -> httpx.Response:
            asked.append(json.loads(request.content))
            reply = '{"category": "expenses.pets", "confidence": 0.9}'
            return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

        feed.sync([_pending()])
        feed.harness.use_transport(httpx.MockTransport(model))
        assert feed.client.post("/categorize/run").json()["ai"] == 1
        assert len(asked) == 1
        assert feed.only_row()["category_path"] == PETS

        feed.sync([posted_as(_pending())])
        feed.harness.use_transport(httpx.MockTransport(model))
        stats = feed.client.post("/categorize/run").json()
        assert stats["ai"] == 0
        assert len(asked) == 1  # the provider is not asked about the posted row
        row = feed.only_row()
        assert row["status"] == "posted"
        assert (row["category_path"], row["category_source"]) == (PETS, "ai")


class TestARuleOrMemorysAnswerIsAskedAgain:
    """What a rule or payee memory chose on the pending is not carried: the
    posted row asks them afresh, so a correction or a rule edit made while
    the charge was pending counts."""

    def _earlier_dining_row(self, feed: Feed) -> str:
        resp = feed.client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": DINING,
                "amount": "-20.00",
                "date": (today() - timedelta(days=30)).isoformat(),
                "payee": "Example Vet",
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    def test_memory_is_asked_again_and_the_next_row_follows_the_correction(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        """Memory gave the pending Dining; the person then corrected the
        payee's earlier row to Pets. The posted row is Pets, and so is the
        payee's next row: a stale answer never becomes the latest choice."""
        earlier = self._earlier_dining_row(feed)
        feed.sync([_pending()])
        (pending,) = [r for r in feed.register() if r["status"] == "pending"]
        assert (pending["category_path"], pending["category_source"]) == (DINING, "deterministic")
        feed.categorize(earlier, PETS)

        posted = posted_as(_pending())
        feed.sync([posted])
        (row,) = [r for r in feed.register() if Decimal(r["amount"]) == Decimal("-80.00")]
        assert row["status"] == "posted"
        assert (row["category_path"], row["category_source"]) == (PETS, "deterministic")

        later = {
            "id": "vet-later",
            "posted": _recent_epoch(0),
            "amount": "-35.00",
            "description": "EXAMPLE VET 0042 FOLLOW-UP",
            "payee": "Example Vet",
        }
        feed.sync([posted, later])
        (row,) = [r for r in feed.register() if Decimal(r["amount"]) == Decimal("-35.00")]
        assert row["category_path"] == PETS

    @pytest.mark.parametrize("confirm", [True, False], ids=["confirm category", "edit description"])
    def test_a_rule_edit_respects_an_explicit_pending_category(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]], confirm: bool
    ) -> None:
        rule_id = feed.rule("Example Vet", DINING)
        feed.sync([_pending()])
        pending = feed.only_row()
        assert (pending["category_path"], pending["category_source"]) == (DINING, "rule")
        edit = {"category": DINING} if confirm else {"memo": "Receipt checked"}
        response = feed.client.patch(f"/transactions/{pending['id']}", json=edit)
        assert response.status_code == 200, response.text
        assert feed.only_row()["category_source"] == ("person" if confirm else "rule")

        pets = next(c["id"] for c in feed.client.get("/categories").json() if c["path"] == PETS)
        resp = feed.client.patch(f"/rules/{rule_id}", json={"category_id": pets})
        assert resp.status_code == 200, resp.text
        feed.sync([posted_as(_pending())])
        row = feed.only_row()
        expected = (DINING, "person") if confirm else (PETS, "rule")
        assert (row["category_path"], row["category_source"]) == expected


class TestPendingTransfers:
    def _choose_savings(self, feed: Feed) -> str:
        resp = feed.client.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        )
        assert resp.status_code == 201, resp.text
        feed.sync([_pending()])
        pending_id = feed.pending_id()
        feed.categorize(pending_id, "[assets.savings]")
        return pending_id

    @pytest.mark.parametrize("amount", ["-80.00", "80.00"])
    def test_transfer_survives_bank_post_and_replay(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]], amount: str
    ) -> None:
        resp = feed.client.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        )
        assert resp.status_code == 201, resp.text
        pending = {**_pending(), "amount": amount}
        feed.sync([pending])
        pending_id = feed.pending_id()
        feed.categorize(pending_id, "[assets.savings]")
        posted = posted_as(pending)
        assert feed.sync([posted])["voided_pendings"] == 1
        assert feed.sync([posted])["imported"] == 0
        _successor_of(feed, pending_id)
        row = feed.only_row()
        assert row["is_transfer"] and row["status"] == "posted"
        assert Decimal(row["amount"]) == Decimal(amount)
        (savings,) = feed.client.get("/transactions", params={"account": "assets.savings"}).json()[
            "items"
        ]
        assert savings["id"] == row["id"]
        assert Decimal(savings["amount"]) == -Decimal(amount)

    @pytest.mark.parametrize("problem", ["different amount", "two posted", "two pending"])
    def test_uncertain_post_needs_review(self, feed: Feed, problem: str) -> None:
        pending_id = self._choose_savings(feed)
        posted = _redescribed(_pending())
        if problem == "two pending":
            feed.sync([_pending(), {**_pending(), "description": "OTHER PENDING"}])
        rows = [{**posted, "amount": "-81.00"}] if problem == "different amount" else [posted]
        if problem == "two posted":
            rows.append({**posted, "description": "SECOND WITHDRAWAL"})
        feed.sync(rows)
        assert all(not row["is_transfer"] for row in feed.register())
        assert not feed.client.get("/transactions", params={"account": "assets.savings"}).json()[
            "items"
        ]
        from purser import db, digest

        with db.get_sessionmaker()() as session:
            block = digest.whats_new(session, materiality=Decimal("1000"))["pendings_vanished"]
        line = next(row for row in block["notable"] if row["transaction_id"] == pending_id)
        assert line["review_transfer_to"] == "assets.savings"

    def _both(
        self, feed: Feed, checking: list[dict[str, Any]], savings: list[dict[str, Any]]
    ) -> None:
        accounts = [
            account_of(savings, account_id="Savings"),
            account_of(checking, account_id="Demo Checking"),
        ]
        feed.harness.use_transport(
            RecordingBackend(lambda *_: multi_payload_of(accounts), backfill=False).transport()
        )
        feed.harness.sync(feed.connection_id)

    @pytest.mark.parametrize("counterpart_arrives", ["before edit", "before post", "with post"])
    def test_two_feeds_count_each_side_once(
        self,
        feed: Feed,
        posted_as: Callable[[dict[str, Any]], dict[str, Any]],
        counterpart_arrives: str,
    ) -> None:
        self._both(feed, [], [])
        feed.harness.map_new(feed.connection_id, "Savings", "assets.savings")
        other = {**_same_identity(_pending()), "amount": "80.00", "description": "SAVINGS CREDIT"}
        self._both(feed, [_pending()], [other] if counterpart_arrives == "before edit" else [])
        pending_id = feed.pending_id()
        feed.categorize(pending_id, "[assets.savings]")
        if counterpart_arrives == "before post":
            self._both(feed, [_pending()], [other])
            assert feed.only_row()["is_transfer"]
        posted = posted_as(_pending())
        self._both(feed, [posted], [other])
        self._both(feed, [posted], [other])
        row = feed.only_row()
        assert row["is_transfer"] and row["status"] == "posted"
        (saving,) = feed.client.get("/transactions", params={"account": "assets.savings"}).json()[
            "items"
        ]
        assert saving["id"] == row["id"] and Decimal(saving["amount"]) == Decimal("80.00")

    @pytest.mark.parametrize("savings_first", [True, False])
    def test_both_banks_pending_when_transfer_chosen(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]], savings_first: bool
    ) -> None:
        self._both(feed, [], [])
        feed.harness.map_new(feed.connection_id, "Savings", "assets.savings")
        outgoing = _pending()
        incoming = {**outgoing, "description": "SAVINGS CREDIT", "amount": "80.00"}
        self._both(feed, [outgoing], [incoming])
        source = feed.only_row()
        feed.categorize(source["id"], "[assets.savings]")
        transfer = feed.only_row()
        assert transfer["is_transfer"]
        if savings_first:
            self._both(feed, [outgoing], [posted_as(incoming)])
        else:
            self._both(feed, [posted_as(outgoing)], [incoming])
        self._both(feed, [posted_as(outgoing)], [posted_as(incoming)])
        self._both(feed, [posted_as(outgoing)], [posted_as(incoming)])
        row = feed.only_row()
        assert row["id"] == transfer["id"] and row["status"] == "posted"
        (saving,) = feed.client.get("/transactions", params={"account": "assets.savings"}).json()[
            "items"
        ]
        assert saving["id"] == row["id"] and Decimal(saving["amount"]) == Decimal("80.00")

    @pytest.mark.parametrize("close_savings", [False, True])
    def test_conflict_on_linked_transfer_leaves_bank_rows_for_review(
        self, feed: Feed, close_savings: bool
    ) -> None:
        from purser import db, digest, transaction_identity

        self._both(feed, [], [])
        feed.harness.map_new(feed.connection_id, "Savings", "assets.savings")
        outgoing = _pending()
        incoming = {**outgoing, "description": "SAVINGS CREDIT", "amount": "80.00"}
        self._both(feed, [outgoing], [incoming])
        feed.categorize(feed.only_row()["id"], "[assets.savings]")
        self._both(feed, [outgoing], [_same_identity(incoming)])
        transfer_id = feed.only_row()["id"]
        savings = next(
            a for a in feed.client.get("/accounts").json() if a["path"] == "assets.savings"
        )
        if close_savings:
            closed = feed.client.post(
                f"/accounts/{savings['id']}/close", json={"adjustment_category": DINING}
            )
            assert closed.status_code == 200, closed.text
        query = {"account": "assets.savings"}
        savings_before = feed.client.get("/transactions", params=query).json()["items"]
        changed = {**_redescribed(outgoing), "amount": "-82.00"}
        purchase = {**changed, "id": "grocer", "amount": "-12.00", "description": "Groceries"}
        feed.sync([changed, purchase])
        assert feed.sync([changed, purchase])["imported"] == 0
        assert [
            (r["id"], r["amount"])
            for r in feed.client.get("/transactions", params=query).json()["items"]
        ] == [(r["id"], r["amount"]) for r in savings_before]
        rows = feed.register()
        assert [(r["id"], Decimal(r["amount"])) for r in rows if r["is_transfer"]] == [
            (transfer_id, Decimal("-80.00"))
        ]
        assert sorted(Decimal(r["amount"]) for r in rows if not r["is_transfer"]) == [
            Decimal("-82.00"),
            Decimal("-12.00"),
        ]
        with db.get_sessionmaker()() as session:
            review = transaction_identity.projected(
                session, digest.whats_new(session, materiality=Decimal("1000"))
            )["pendings_vanished"]
        assert review["count"] == 1
        (line,) = review["notable"]
        assert (line["account"], line["review_transfer_to"], line["retained_transfer_id"]) == (
            CHECKING,
            "assets.savings",
            transfer_id,
        )
        if close_savings:
            reopened = feed.client.post(f"/accounts/{savings['id']}/reopen")
            assert reopened.status_code == 200, reopened.text
        unlinked = feed.client.post(f"/transactions/{transfer_id}/unlink-transfer")
        assert unlinked.status_code == 200, unlinked.text
        feed.sync([changed, purchase])
        assert sorted(Decimal(r["amount"]) for r in feed.register()) == [
            Decimal("-82.00"),
            Decimal("-12.00"),
        ]

    @pytest.mark.parametrize("cause", ["amount changed", "ambiguous postings"])
    def test_converted_pending_keeps_its_absorbed_opposite_bank_row_on_conflict(
        self, feed: Feed, cause: str
    ) -> None:
        from purser import db, digest

        self._both(feed, [], [])
        feed.harness.map_new(feed.connection_id, "Savings", "assets.savings")
        self._both(feed, [_pending()], [])
        transfer_id = feed.only_row()["id"]
        feed.categorize(transfer_id, "[assets.savings]")
        saving = {**_same_identity(_pending()), "description": "SAVINGS CREDIT", "amount": "80.00"}
        self._both(feed, [_pending()], [saving])
        posted = _redescribed(_pending())
        rows = (
            [{**posted, "amount": "-81.00"}]
            if cause == "amount changed"
            else [posted, {**posted, "id": "second", "description": "SECOND POSTING"}]
        )
        self._both(feed, rows, [saving])
        self._both(feed, rows, [saving])
        assert len(feed.register()) == len(rows) + 1
        assert {r["id"] for r in feed.register() if r["is_transfer"]} == {transfer_id}
        with db.get_sessionmaker()() as session:
            block = digest.whats_new(session)["pendings_vanished"]
        assert block["count"] == 1 and block["notable"][0]["retained_transfer_id"] == transfer_id

    def test_receipt_can_join_posted_transfer_after_its_other_account_closes(
        self, feed: Feed, posted_as: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        self._both(feed, [], [])
        feed.harness.map_new(feed.connection_id, "Savings", "assets.savings")
        checking = _pending()
        savings = {**checking, "description": "SAVINGS CREDIT", "amount": "80.00"}
        self._both(feed, [checking], [savings])
        feed.categorize(feed.only_row()["id"], "[assets.savings]")
        self._both(feed, [checking], [_same_identity(savings)])
        transfer = feed.only_row()
        assert transfer["status"] == "posted"
        account = next(
            a for a in feed.client.get("/accounts").json() if a["path"] == "assets.savings"
        )
        closed = feed.client.post(
            f"/accounts/{account['id']}/close", json={"adjustment_category": DINING}
        )
        assert closed.status_code == 200, closed.text
        account_query = {"account": "assets.savings"}
        before = feed.client.get("/transactions", params=account_query).json()["items"]

        posted = posted_as(checking)
        assert feed.sync([posted])["voided_pendings"] == 1
        assert feed.sync([posted])["imported"] == 0
        row = feed.only_row()
        assert row["is_transfer"] and row["id"] == transfer["id"]
        after = feed.client.get("/transactions", params=account_query).json()["items"]
        assert [(r["id"], r["amount"]) for r in after] == [(r["id"], r["amount"]) for r in before]

    def test_later_choice_on_posted_row_stands_and_transfer_is_reported(self, feed: Feed) -> None:
        from purser import db, digest

        pending_id = self._choose_savings(feed)
        posted = _redescribed(_pending())
        feed.sync([_pending(), posted])
        (bank,) = [r for r in feed.register() if r["status"] == "posted"]
        feed.categorize(bank["id"], DINING)
        feed.sync([posted])
        assert feed.only_row()["category_path"] == DINING
        with db.get_sessionmaker()() as session:
            block = digest.whats_new(session)["pendings_vanished"]
        assert [(r["transaction_id"], r["review_transfer_to"]) for r in block["notable"]] == [
            (pending_id, "assets.savings")
        ]

    def test_hand_entered_pending_transfer_takes_the_banks_row(self, feed: Feed) -> None:
        assert (
            feed.client.post(
                "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
            ).status_code
            == 201
        )
        transfer = feed.client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": "assets.savings",
                "amount": "80.00",
                "date": today().isoformat(),
                "status": "pending",
            },
        )
        assert transfer.status_code == 201, transfer.text
        feed.sync([_pending()])
        posted = _same_identity(_pending())
        feed.sync([posted])
        feed.sync([posted])
        row = feed.only_row()
        assert (
            row["id"] == transfer.json()["id"] and row["status"] == "posted" and row["is_transfer"]
        )
        (saving,) = feed.client.get("/transactions", params={"account": "assets.savings"}).json()[
            "items"
        ]
        assert saving["id"] == row["id"] and Decimal(saving["amount"]) == Decimal("80.00")


class TestPendingSplits:
    @pytest.mark.parametrize("dropped_first", [False, True])
    def test_a_bank_pending_keeps_its_split_when_it_posts(
        self, feed: Feed, posted_as, dropped_first: bool
    ) -> None:
        pending = _pending()
        feed.sync([pending])
        pending_id = feed.pending_id()
        resp = feed.client.put(
            f"/transactions/{pending_id}/split",
            json={
                "lines": [
                    {"category": PETS, "amount": "-40.00"},
                    {"category": DINING, "amount": "-40.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        if dropped_first:
            if posted_as is _redescribed:
                pytest.skip("another identity: nothing ties the row to the dropped pending")
            feed.sync([])  # voided as vanished; the bank posts it later (#1595)
        feed.sync([posted_as(pending)])
        row = feed.only_row()
        assert row["status"] == "posted" and row["split_lines"] == 2
        detail = feed.client.get(f"/transactions/{pending_id}").json()
        assert [(line["target"], Decimal(line["amount"])) for line in detail["split"]["lines"]] == [
            (PETS, Decimal("-40.00")),
            (DINING, Decimal("-40.00")),
        ]

    @pytest.mark.parametrize("linked", [False, True])
    def test_changed_amount_only_carries_with_bank_link(
        self, feed: Feed, monkeypatch: pytest.MonkeyPatch, linked: bool
    ) -> None:
        from purser.feed import envelope
        from purser.feed.providers.simplefin import SimpleFin

        pending = {**_pending(), "amount": "-52.00"}
        if linked:
            pending["identity"] = "example-provider-id"

            def identities(
                self: SimpleFin, account: dict[str, Any], *, mirror: bool = False
            ) -> list[str]:
                return [
                    envelope.stated_identity(row["identity"]) for row in account["transactions"]
                ]

            monkeypatch.setattr(SimpleFin, "row_identities", identities)
        feed.sync([pending])
        pending_id = feed.pending_id()
        split = feed.client.put(
            f"/transactions/{pending_id}/split",
            json={
                "lines": [
                    {"category": PETS, "amount": "-40.00"},
                    {"category": DINING, "amount": "-12.00"},
                ]
            },
        )
        assert split.status_code == 200, split.text
        posted = {**_same_identity(pending), "amount": "-61.00"}
        feed.sync([posted])
        row = feed.only_row()
        assert Decimal(row["amount"]) == Decimal("-61.00")
        if linked:
            detail = feed.client.get(f"/transactions/{pending_id}").json()
            assert [Decimal(line["amount"]) for line in detail["split"]["lines"]] == [
                Decimal("-49.00"),
                Decimal("-12.00"),
            ]
        else:
            assert row["id"] != pending_id
            assert not row["split_lines"]
