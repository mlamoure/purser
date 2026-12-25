"""Confirm a scheduled transaction automatically within a tolerance (issue
#705, DESIGN decision 142), and the review card's undo paths.

A schedule's ``amount_match`` says which amounts agree: ``within`` an amount or
a percent, or ``any`` amount. With the bank's text and the date (within
``match_days``) agreeing too, the row matches on its own unless something
competes. A match at another amount is listed under "Confirmed automatically" and
can be sent back to review; a pair a person sent back is never
confirmed on its own again. A decided match card can be undone.

Synthetic data only. Schedule instances materialize from the test clock's
today (``tests.conftest.today``).
"""

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from purser.core import matching as core
from tests.conftest import today
from tests.revision_rows import live_revision_id
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call

PAYEE = "City Utilities"


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    resp = admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    assert resp.status_code == 201, resp.text
    resp = admin_client.post(
        "/categories",
        json={"name": "Utilities", "type": "category_expense", "path": "expenses.utilities"},
    )
    assert resp.status_code == 201, resp.text


def _schedule(client: TestClient, rrule: str = "FREQ=MONTHLY", **fields: Any) -> dict[str, Any]:
    """An estimated monthly bill of about 180.00 from today, on ``exact``
    unless a test says otherwise (an estimated schedule starts at ``any``,
    decision 197; these tests set the option themselves)."""
    body: dict[str, Any] = {
        "amount_match": "exact",
        "account": "assets.checking",
        "category": "expenses.utilities",
        "rrule": rrule,
        "dtstart": today().isoformat(),
        "amount_type": "estimated",
        "estimate_basis": "last",
        "amount": "-180.00",
        "autopost_policy": "wait_for_match",
        "payee": PAYEE,
        **fields,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _instances(client: TestClient, schedule_id: str) -> list[dict[str, Any]]:
    return list(client.get(f"/schedules/{schedule_id}").json()["instances"])


def _due(client: TestClient, schedule_id: str) -> date:
    return date.fromisoformat(_instances(client, schedule_id)[0]["date"])


def _bank(client: TestClient, engine: Engine, amount: str, on: date, payee: str = PAYEE) -> str:
    return _imported(client, engine, "assets.checking", amount, on, payee=payee)


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/matching/run")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _match_row(engine: Engine, posted_id: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT id::text AS id, expected_id::text AS expected_id, state, auto_rule,"
                " decided_at, review_reason FROM matches WHERE posted_id = :p"
                " ORDER BY created_at DESC, decided_at DESC NULLS FIRST LIMIT 1"
            ),
            {"p": posted_id},
        ).one()


def _open_cards(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "match"})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _suggestion_events(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT count(*) FROM events WHERE type LIKE 'suggestion.%'")
        ).scalar_one()


def _decide(client: TestClient, card_id: str, decision: str) -> Any:
    return client.post(f"/suggestions/{card_id}/decide", json={"decision": decision})


# --------------------------------------------------------------------------
# The rule itself (pure)
# --------------------------------------------------------------------------


def _scored(agreement: core.Agreement, *, ambiguous: bool = False) -> core.Scored:
    return core.Scored(
        expected_id=uuid4(),
        candidate_id=uuid4(),
        score=0.8,
        variance=Decimal("-6.00"),
        tier=core.Tier.PROPOSED,
        agreement=agreement,
        ambiguous=ambiguous,
    )


class TestTheRule:
    def test_within_takes_the_amount_or_the_percent(self) -> None:
        within = core.AmountMatch(mode="within", amount=Decimal("5"), percent=Decimal("2"))
        assert core.within_tolerance(within, Decimal("-180.00"), Decimal("-5.00"))  # amount
        assert core.within_tolerance(within, Decimal("-180.00"), Decimal("3.60"))  # 2%
        assert not core.within_tolerance(within, Decimal("-180.00"), Decimal("-5.01"))
        percent_only = core.AmountMatch(mode="within", percent=Decimal("10"))
        assert core.within_tolerance(percent_only, Decimal("4628.59"), Decimal("7.20"))
        assert not core.within_tolerance(percent_only, Decimal("0"), Decimal("0.01"))
        assert core.within_tolerance(core.AmountMatch(mode="any"), Decimal("0.12"), Decimal("9"))
        exact = core.AmountMatch(mode="exact")
        assert core.within_tolerance(exact, Decimal("-180.00"), Decimal("0"))
        assert not core.within_tolerance(exact, Decimal("-180.00"), Decimal("0.01"))

    @given(
        expected=st.decimals(min_value=-10000, max_value=10000, places=2),
        variance=st.decimals(min_value=-10000, max_value=10000, places=2),
    )
    def test_an_amount_at_least_the_difference_always_confirms(
        self, expected: Decimal, variance: Decimal
    ) -> None:
        rule = core.AmountMatch(mode="within", amount=abs(variance))
        assert core.within_tolerance(rule, expected, variance)

    def test_the_review_reason_names_the_first_cause(self) -> None:
        everything = core.Agreement(bank_text=True, amount=True, date=True)
        nothing = core.Agreement(bank_text=False, amount=False, date=False)
        assert core.review_reason(_scored(everything, ambiguous=True)) == "ambiguous"
        assert core.review_reason(_scored(nothing)) == "payee"
        assert core.review_reason(_scored(core.Agreement(True, False, False))) == "price_changed"
        assert core.review_reason(_scored(core.Agreement(True, True, False))) == "difference"


# --------------------------------------------------------------------------
# The matcher
# --------------------------------------------------------------------------


class TestTheMatcher:
    def test_ask_proposes_and_the_card_says_why(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, memo="Electric bill")
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-195.00", due + timedelta(days=1))

        assert _run(client)["proposed"] == 1
        # The bank's text and the date agree; only the amount fails "exact",
        # so the card says the amount changed (decision 197).
        assert _match_row(migrated_engine, posted).review_reason == "price_changed"
        (card,) = _open_cards(client)
        draft = card["draft"]
        assert draft["label"] == PAYEE
        assert draft["note"] == "Electric bill"
        assert draft["posted_description"] == PAYEE
        assert draft["schedule_id"] == schedule["id"]
        assert draft["amount_estimated"] is True
        assert draft["reason"] == "price_changed"
        assert card["headline"].endswith("15.00 more than scheduled")

    def test_within_a_percent_confirms_and_is_listed(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="within", within_percent="5")
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-186.00", due + timedelta(days=1))

        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"]) == (1, 0), stats
        match = _match_row(migrated_engine, posted)
        assert (match.state, match.auto_rule) == ("confirmed", "within")
        assert match.decided_at is not None
        assert _open_cards(client) == []
        (item,) = client.get("/matching/auto-confirmed").json()
        assert (item["match_id"], item["rule"], item["label"]) == (match.id, "within", PAYEE)
        assert Decimal(item["variance"]) == Decimal("-6.00")
        assert Decimal(item["expected_amount"]) == Decimal("-180.00")
        assert item["posted_description"] == PAYEE
        assert client.get("/matching/auto-confirmed", params={"days": 1}).json()

    def test_outside_the_tolerance_it_asks(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="within", within_percent="5")
        due = _due(client, schedule["id"])
        _bank(client, migrated_engine, "-195.00", due + timedelta(days=1))
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"]) == (0, 1), stats

    def test_an_amount_floor_covers_small_differences(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="within", within_amount="10.00")
        due = _due(client, schedule["id"])
        _bank(client, migrated_engine, "-189.50", due)
        assert _run(client)["rule_confirmed"] == 1

    def test_any_amount_confirms_inside_the_days(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="any", match_days=1)
        due = _due(client, schedule["id"])
        _bank(client, migrated_engine, "-95.00", due + timedelta(days=1))
        assert _run(client)["rule_confirmed"] == 1

    def test_any_amount_still_asks_outside_the_days(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="any", match_days=1)
        due = _due(client, schedule["id"])
        _bank(client, migrated_engine, "-95.00", due + timedelta(days=3))
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"]) == (0, 1), stats

    def test_a_payee_that_disagrees_is_never_rule_confirmed(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="any")
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.00", due, payee="City Util Payment")
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"]) == (0, 1), stats
        assert _match_row(migrated_engine, posted).review_reason == "payee"

    def test_two_likely_rows_are_never_rule_confirmed(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="any")
        due = _due(client, schedule["id"])
        first = _bank(client, migrated_engine, "-95.00", due + timedelta(days=1))
        second = _bank(client, migrated_engine, "-96.00", due + timedelta(days=1))
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["proposed"]) == (0, 1), stats
        with migrated_engine.connect() as conn:
            reason = conn.execute(
                text(
                    "SELECT review_reason FROM matches WHERE state = 'proposed'"
                    " AND posted_id IN (:a, :b)"
                ),
                {"a": first, "b": second},
            ).scalar_one()
        assert reason == "ambiguous"

    def test_setting_a_rule_settles_the_waiting_proposals(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-186.00", due + timedelta(days=1))
        assert _run(client)["proposed"] == 1

        resp = client.patch(
            f"/schedules/{schedule['id']}",
            json={"amount_match": "within", "within_percent": "5"},
        )
        assert resp.status_code == 200, resp.text
        assert (resp.json()["amount_match"], resp.json()["within_percent"]) == (
            "within",
            "5.00",
        )
        match = _match_row(migrated_engine, posted)
        assert (match.state, match.auto_rule) == ("confirmed", "within")
        assert _open_cards(client) == []

    def test_setting_a_rule_first_withdraws_a_proposal_whose_line_is_settled(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#824 round 4 item 3: an open proposal on bank row X while X's
        replacement already settles another bill (the state an earlier
        version could leave) is withdrawn when a rule is set, as a matching
        pass would withdraw it, instead of waiting for a person."""
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        bank = _bank(client, migrated_engine, "-186.00", due + timedelta(days=1))
        assert _run(client)["proposed"] == 1
        proposal = _match_row(migrated_engine, bank)
        resp = client.patch(f"/transactions/{bank}", json={"category": "expenses.utilities"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == bank
        replacement = live_revision_id(bank)
        other = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.utilities",
                "amount": "-186.00",
                "date": (due + timedelta(days=1)).isoformat(),
                "payee": PAYEE,
                "status": "expected",
            },
        )
        assert other.status_code == 201, other.text
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO matches (expected_id, posted_id, score, variance, state)"
                    " VALUES (:e, :p, 1.0, 0, 'confirmed')"
                ),
                {"e": other.json()["id"], "p": replacement},
            )
            conn.execute(
                text("UPDATE transactions SET status = 'void', superseded_by = :p WHERE id = :e"),
                {"e": other.json()["id"], "p": replacement},
            )
        assert [c["id"] for c in _open_cards(client)]  # the card still waits

        resp = client.patch(
            f"/schedules/{schedule['id']}",
            json={"amount_match": "within", "within_percent": "5"},
        )
        assert resp.status_code == 200, resp.text
        with migrated_engine.connect() as conn:
            state = conn.execute(
                text("SELECT state FROM matches WHERE id = :i"), {"i": proposal.id}
            ).scalar_one()
            confirmed = conn.execute(
                text("SELECT count(*) FROM matches WHERE state = 'confirmed'")
            ).scalar_one()
        assert state == "rejected"
        assert confirmed == 1
        assert _open_cards(client) == []


# --------------------------------------------------------------------------
# Back to review, and undo
# --------------------------------------------------------------------------


class TestBackToReview:
    def test_a_rule_confirmation_sent_back_stays_with_the_person(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, amount_match="any")
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-95.00", due + timedelta(days=1))
        assert _run(client)["rule_confirmed"] == 1
        confirmed = _match_row(migrated_engine, posted)

        resp = client.post(f"/matching/{confirmed.id}/review")
        assert resp.status_code == 200, resp.text
        returned = _match_row(migrated_engine, posted)
        assert (returned.state, returned.review_reason) == ("proposed", "returned")
        assert returned.expected_id != confirmed.expected_id  # the unmatch clone
        (card,) = _open_cards(client)
        assert card["id"] == resp.json()["suggestion_id"]
        assert client.get("/matching/auto-confirmed").json() == []

        # Neither the next pass nor the rule settles it again …
        stats = _run(client)
        assert (stats["rule_confirmed"], stats["auto_matched"]) == (0, 0), stats
        assert _match_row(migrated_engine, posted).state == "proposed"
        # … and once rejected, the slot is not rule-confirmed with this row either.
        assert _decide(client, card["id"], "reject").status_code == 200
        assert _run(client)["rule_confirmed"] == 0

    def test_undo_a_confirm_reopens_the_same_card(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-195.00", due + timedelta(days=1))
        _run(client)
        (card,) = _open_cards(client)
        assert _decide(client, card["id"], "accept").status_code == 200
        assert _match_row(migrated_engine, posted).state == "confirmed"

        resp = client.post(f"/suggestions/{card['id']}/undo")
        assert resp.status_code == 200, resp.text
        assert (resp.json()["id"], resp.json()["status"]) == (card["id"], "open")
        match = _match_row(migrated_engine, posted)
        assert (match.state, match.review_reason) == ("proposed", "returned")
        _run(client)
        assert _match_row(migrated_engine, posted).state == "proposed"
        assert _decide(client, card["id"], "accept").status_code == 200

    def test_undo_a_rejection_forgets_it(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-195.00", due + timedelta(days=1))
        _run(client)
        (card,) = _open_cards(client)
        assert _decide(client, card["id"], "reject").status_code == 200

        resp = client.post(f"/suggestions/{card['id']}/undo")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "open"
        assert _match_row(migrated_engine, posted).state == "proposed"
        _run(client)
        assert [c["id"] for c in _open_cards(client)] == [card["id"]]

    @pytest.mark.parametrize("had_card", [True, False])
    def test_an_undone_match_can_be_asked_about_again(
        self, seeded: None, client: TestClient, migrated_engine: Engine, had_card: bool
    ) -> None:
        """Undoing the match rejects the pair and opens the slot as a new
        row; undoing that rejection finds the new row and opens the card."""
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        amount = "-195.00" if had_card else "-180.00"
        posted = _bank(client, migrated_engine, amount, due + timedelta(days=1))
        _run(client)
        if had_card:
            (card,) = _open_cards(client)
            assert _decide(client, card["id"], "accept").status_code == 200
        before = _suggestion_events(migrated_engine)
        match = _match_row(migrated_engine, posted)
        assert client.post(f"/matching/{match.id}/unmatch").status_code == 200
        if not had_card:  # nothing was open, so nothing says it was
            assert _suggestion_events(migrated_engine) == before
        _run(client)
        assert _open_cards(client) == []
        (rejected,) = client.get(
            "/suggestions", params={"kind": "match", "status": "rejected"}
        ).json()

        resp = client.post(f"/suggestions/{rejected['id']}/undo")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "open"
        assert (
            resp.json()["draft"]["expected_id"]
            == _instances(client, schedule["id"])[0]["transaction_id"]
        )
        _run(client)
        (card,) = _open_cards(client)
        assert card["id"] == resp.json()["id"]
        params = {"kind": "match", "status": "rejected"}
        assert client.get("/suggestions", params=params).json() == []
        assert _decide(client, card["id"], "accept").status_code == 200

    def test_a_pair_undone_then_matched_by_hand_can_go_back_to_review(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The later decision wins: matching the two by hand forgets that the
        undo rejected them, so the card can open again."""
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        posted = _bank(client, migrated_engine, "-180.00", due)
        _run(client)
        undone = client.post(f"/matching/{_match_row(migrated_engine, posted).id}/unmatch")
        assert undone.status_code == 200, undone.text
        again = client.post(
            "/matching/match",
            json={"expected_id": undone.json()["recreated_expected_id"], "posted_id": posted},
        )
        assert again.status_code == 200, again.text
        params = {"kind": "match", "status": "rejected"}
        assert client.get("/suggestions", params=params).json() == []

        resp = client.post(f"/matching/{again.json()['id']}/review")
        assert resp.status_code == 200, resp.text
        (card,) = _open_cards(client)
        assert card["id"] == resp.json()["suggestion_id"]
        _run(client)
        assert [c["id"] for c in _open_cards(client)] == [card["id"]]

    def test_undo_is_refused_once_the_rows_moved_on(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        instance = _instances(client, schedule["id"])[0]
        due = date.fromisoformat(instance["date"])
        _bank(client, migrated_engine, "-195.00", due + timedelta(days=1))
        _run(client)
        (card,) = _open_cards(client)
        assert _decide(client, card["id"], "reject").status_code == 200
        other = _bank(client, migrated_engine, "-180.00", due + timedelta(days=20))
        paid = client.post(
            "/matching/match",
            json={"expected_id": instance["transaction_id"], "posted_id": other},
        )
        assert paid.status_code == 200, paid.text

        resp = client.post(f"/suggestions/{card['id']}/undo")
        assert resp.status_code == 422, resp.text
        assert (
            client.get(f"/suggestions/{card['id']}").json()["status"] == "rejected"
        )  # nothing changed

    def test_undo_is_refused_once_the_line_settles_another_bill(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#824 round 4 item 3: reject the card for bank row X, correct X to
        X', settle another bill against X', then undo the rejection. Before,
        the card reopened on X and its accept answered 422 until the next
        pass withdrew it. The line already settles a bill: refused now."""
        schedule = _schedule(client)
        due = _due(client, schedule["id"])
        bank = _bank(client, migrated_engine, "-195.00", due + timedelta(days=1))
        _run(client)
        (card,) = _open_cards(client)
        assert _decide(client, card["id"], "reject").status_code == 200
        resp = client.patch(f"/transactions/{bank}", json={"category": "expenses.utilities"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == bank
        replacement = live_revision_id(bank)
        assert replacement != bank
        other = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.utilities",
                "amount": "-195.00",
                "date": (due + timedelta(days=1)).isoformat(),
                "payee": PAYEE,
                "status": "expected",
            },
        )
        assert other.status_code == 201, other.text
        paid = client.post(
            "/matching/match", json={"expected_id": other.json()["id"], "posted_id": replacement}
        )
        assert paid.status_code == 200, paid.text

        resp = client.post(f"/suggestions/{card['id']}/undo")
        assert resp.status_code == 422, resp.text
        assert "has another match since" in resp.json()["detail"]
        assert client.get(f"/suggestions/{card['id']}").json()["status"] == "rejected"
        assert _open_cards(client) == []
        with migrated_engine.connect() as conn:
            live = conn.execute(
                text("SELECT count(*) FROM matches WHERE posted_id = :p AND state = 'proposed'"),
                {"p": bank},
            ).scalar_one()
        assert live == 0

    def test_an_open_card_has_nothing_to_undo(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        _bank(client, migrated_engine, "-195.00", _due(client, schedule["id"]))
        _run(client)
        (card,) = _open_cards(client)
        assert client.post(f"/suggestions/{card['id']}/undo").status_code == 422


# --------------------------------------------------------------------------
# The offer, the order, validation, MCP
# --------------------------------------------------------------------------


class TestTheOffer:
    def test_the_second_confirm_offers_a_rule(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client, rrule="FREQ=WEEKLY")
        first, second = _instances(client, schedule["id"])[:2]
        _bank(client, migrated_engine, "-183.00", date.fromisoformat(first["date"]))
        _bank(client, migrated_engine, "-181.00", date.fromisoformat(second["date"]))
        _run(client)
        cards = sorted(_open_cards(client), key=lambda c: c["draft"]["expected_date"])
        assert len(cards) == 2

        one = _decide(client, cards[0]["id"], "accept")
        assert one.status_code == 200, one.text
        assert one.json()["amount_match_offer"] is None  # one confirmed match so far
        two = _decide(client, cards[1]["id"], "accept").json()
        offer = two["amount_match_offer"]
        assert (offer["schedule_id"], offer["confirmed"]) == (schedule["id"], 2)
        # 3.00 of 180.00 is 1.7%: the smallest offered step that fits is 2%.
        assert Decimal(offer["suggested_percent"]) == Decimal(2)

        resp = client.patch(f"/schedules/{schedule['id']}", json={"amount_match": "any"})
        assert resp.status_code == 200, resp.text


class TestOrder:
    def test_largest_difference_first(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        small = _schedule(client)
        large = _schedule(client, payee="Harbor Gas", memo=None)
        _bank(client, migrated_engine, "-190.00", _due(client, small["id"]))
        _bank(client, migrated_engine, "-90.00", _due(client, large["id"]), payee="Harbor Gas")
        _run(client)
        resp = client.get("/suggestions", params={"kind": "match", "sort": "difference"})
        assert resp.status_code == 200, resp.text
        assert [c["draft"]["label"] for c in resp.json()] == ["Harbor Gas", PAYEE]
        page = client.get(
            "/suggestions", params={"kind": "match", "sort": "difference", "offset": 1}
        ).json()
        assert [c["draft"]["label"] for c in page] == [PAYEE]


class TestValidation:
    @pytest.mark.parametrize(
        "fields",
        [
            {"amount_match": "within"},
            {"amount_match": "any", "within_amount": "5"},
            {"amount_match": "exact", "within_percent": "5"},
            {"amount_match": "within", "within_percent": "0"},
            {"amount_match": "within", "within_percent": "150"},
            {"amount_match": "within", "within_amount": "-1"},
            {"amount_match": "any", "match_days": 6},
            {"amount_match": "sometimes"},
        ],
    )
    def test_a_rule_that_does_not_add_up_is_refused(
        self, seeded: None, client: TestClient, fields: dict[str, Any]
    ) -> None:
        body = {
            "account": "assets.checking",
            "category": "expenses.utilities",
            "rrule": "FREQ=MONTHLY",
            "amount": "-180.00",
            "payee": PAYEE,
            **fields,
        }
        resp = client.post("/schedules", json=body)
        assert resp.status_code == 422, resp.text

    def test_days_alone_adjust_the_rule(self, seeded: None, client: TestClient) -> None:
        schedule = _schedule(client, amount_match="within", within_amount="2")
        resp = client.patch(f"/schedules/{schedule['id']}", json={"match_days": 5})
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert (out["amount_match"], out["within_amount"], out["match_days"]) == (
            "within",
            "2.0000",
            5,
        )
        refused = client.patch(f"/schedules/{schedule['id']}", json={"within_percent": "5"})
        assert refused.status_code == 422, refused.text

    def test_the_database_refuses_within_without_a_tolerance(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule = _schedule(client)
        with pytest.raises(IntegrityError), migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE schedules SET amount_match = 'within' WHERE id = :id"),
                {"id": schedule["id"]},
            )


class TestOverMcp:
    def test_an_agent_sets_a_rule_and_it_settles_the_waiting_proposal(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        live_server: LiveServer,
    ) -> None:
        schedule = _schedule(client)
        posted = _bank(client, migrated_engine, "-95.00", _due(client, schedule["id"]))
        assert _run(client)["proposed"] == 1
        operator = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
        assert operator.status_code == 201, operator.text

        (updated, listed) = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [
                ("update_schedule", {"schedule_id": schedule["id"], "amount_match": "any"}),
                ("list_schedules", {}),
            ],
        )

        assert (updated["amount_match"], updated["auto_confirmed"]) == ("any", 1), updated
        assert _match_row(migrated_engine, posted).auto_rule == "any"
        # A list result arrives as structured content: {"result": [...]}.
        items = listed["result"] if isinstance(listed, dict) else listed
        assert [s["amount_match"] for s in items] == ["any"]
