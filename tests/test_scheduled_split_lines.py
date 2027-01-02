"""A scheduled split is real from entry onward, and the forecast reads its
lines while it is planned (#1316, decision 308; amends 189, 248, 250, 301).

The synthetic paycheck of ``test_schedule_lines``: 2500.00 into checking,
written as gross pay 4000.00, taxes -900.00 and 600.00 to savings (the
``[Account]`` line, -600.00 in the flat form's sign). Dates come from the
pinned clock (#533); money is Decimal everywhere (guardrail 1).
"""

import threading
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from tests.conftest import reset_db, today
from tests.test_hand_entry_settlement import CHECKING, SAVINGS, _connect, _session
from tests.test_recommended_split import _propose
from tests.test_schedule_lines import (
    BONUS,
    LINES,
    SALARY,
    TAXES,
    _balances,
    _feed,
    _head,
    _lines_of,
    _match,
    _paycheck,
    _seed_pay,
    _split_cards,
    _zero_sum,
)

SAVINGS_LINE = Decimal("600.00")
RESERVE = "assets.reserve"
# Four lines, two of them account lines: 4000 - 900 - 600 - 400 = 2100.
TWO_ACCOUNT_LINES = [*LINES, {"category": f"[{RESERVE}]", "amount": "-400.00"}]


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed_pay(admin_client)
    resp = admin_client.post(
        "/accounts", json={"name": "Reserve", "type": "savings", "path": RESERVE}
    )
    assert resp.status_code == 201, resp.text


def _forecast(client: TestClient, account: str, days: int = 120) -> dict[str, Any]:
    resp = client.get("/forecast", params={"account": account, "days": days})
    assert resp.status_code == 200, resp.text
    out: dict[str, Any] = resp.json()
    return out


def _forecast_events(client: TestClient, account: str, days: int = 120) -> list[dict[str, Any]]:
    return [
        {**event, "date": day["date"]}
        for day in _forecast(client, account, days)["days"]
        for event in day["events"]
    ]


def _occurrence_legs(
    schedule_id: str, account: str, on: date | None = None
) -> list[tuple[str, Decimal]]:
    """(status, amount) of every live leg the schedule's occurrence dated
    ``on`` (default today) books on ``account``."""
    with _session() as session:
        rows = session.execute(
            text(
                "SELECT t.status, p.amount FROM transactions t "
                "JOIN postings p ON p.transaction_id = t.id "
                "JOIN accounts a ON a.id = p.account_id "
                "WHERE t.schedule_id = :s AND a.path = :a AND t.superseded_by IS NULL "
                "AND t.status <> 'void' AND t.date = :d"
            ),
            {"s": schedule_id, "a": account, "d": on or today()},
        ).all()
    return [(str(r[0]), Decimal(r[1])) for r in rows]


def _today_occurrence(schedule_id: str) -> tuple[str, str]:
    with _session() as session:
        row = session.execute(
            text(
                "SELECT id, status FROM transactions WHERE schedule_id = :s AND date = :d "
                "AND superseded_by IS NULL AND status <> 'void'"
            ),
            {"s": schedule_id, "d": today()},
        ).one()
    return str(row[0]), str(row[1])


def _entered(client: TestClient, **fields: Any) -> tuple[dict[str, Any], str]:
    """A paycheck due today with automatic entry: entered on create."""
    schedule = _paycheck(client, autopost_policy="auto_post", **fields)
    occurrence, status = _today_occurrence(schedule["id"])
    assert status == "pending"
    return schedule, occurrence


def _live_merges() -> int:
    with _session() as session:
        count: int = session.execute(
            text("SELECT count(*) FROM merges WHERE unmerged_at IS NULL")
        ).scalar_one()
    return count


def _settle_b_rows() -> None:
    from purser import matching

    matching.run_matching_job()


def _amounts(lines: list[tuple[str, Decimal]]) -> list[tuple[str, Decimal]]:
    return [(target, Decimal(amount).quantize(Decimal("0.01"))) for target, amount in lines]


EXPECTED_LINES = [
    (SALARY, Decimal("4000.00")),
    (TAXES, Decimal("-900.00")),
    (f"[{SAVINGS}]", Decimal("-600.00")),
]


class TestPlannedForecast:
    def test_the_receiving_account_forecasts_its_line_on_every_occurrence(
        self, seeded: None, client: TestClient
    ) -> None:
        # The first pay date is ahead, so every occurrence is planned: the
        # first ones materialized, the later ones projected from the rule.
        _paycheck(client, dtstart=(today() + timedelta(days=5)).isoformat())

        checking = _forecast_events(client, CHECKING)
        assert {Decimal(e["amount"]) for e in checking} == {Decimal("2500")}, checking
        assert any(e["projected"] for e in checking) and any(not e["projected"] for e in checking)
        pay_dates = sorted(e["date"] for e in checking)

        savings = _forecast_events(client, SAVINGS)
        assert {Decimal(e["amount"]) for e in savings} == {SAVINGS_LINE}, savings
        assert sorted(e["date"] for e in savings) == pay_dates
        assert all(e["basis"] == "fixed" for e in savings)

    def test_a_proposed_match_on_the_schedule_s_account_leaves_the_line(
        self, seeded: None, client: TestClient
    ) -> None:
        """Decision 308 (Q1): the proposal is visible on A, where its bank row
        is; B keeps its planned line and counts nothing new."""
        schedule = _paycheck(client)
        bank = _feed()
        occurrence, _ = _today_occurrence(schedule["id"])
        match_id = _match(client, occurrence, bank)
        resp = client.post(f"/matching/{match_id}/review")
        assert resp.status_code == 200, resp.text

        savings = _forecast(client, SAVINGS, days=20)
        events = [e for d in savings["days"] for e in d["events"]]
        assert [Decimal(e["amount"]) for e in events] == [SAVINGS_LINE]
        assert savings["coverage"]["matches_pending"] == 0
        assert _forecast(client, CHECKING, days=20)["coverage"]["matches_pending"] == 1


class TestEntry:
    def test_automatic_entry_books_the_line_on_the_receiving_account(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule, occurrence = _entered(client)
        assert _occurrence_legs(schedule["id"], SAVINGS) == [("pending", SAVINGS_LINE)]
        assert _amounts(_lines_of(client, occurrence)) == EXPECTED_LINES
        assert _balances(client)[SAVINGS] == SAVINGS_LINE
        # Counted once: the pending entry is in the balance, not in the events.
        savings = _forecast_events(client, SAVINGS, days=20)
        assert not any(Decimal(e["amount"]) == SAVINGS_LINE for e in savings), savings
        _zero_sum()

    def test_manual_enter_books_the_line_on_the_receiving_account(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client)
        occurrence, status = _today_occurrence(schedule["id"])
        assert status == "expected"
        assert _occurrence_legs(schedule["id"], SAVINGS) == []

        resp = client.post(f"/expected/{occurrence}/enter")
        assert resp.status_code == 200, resp.text

        assert _occurrence_legs(schedule["id"], SAVINGS) == [("pending", SAVINGS_LINE)]
        assert _balances(client)[SAVINGS] == SAVINGS_LINE
        # The entry is the receiving account's register row too.
        listed = client.get("/transactions", params={"account": SAVINGS}).json()
        rows = listed["items"] if isinstance(listed, dict) else listed
        assert any(str(uuid.UUID(r["id"])) == occurrence for r in rows), rows

    @pytest.mark.parametrize(
        ("rule", "expected"),
        [
            ("line", [(SALARY, "3900.00"), (TAXES, "-900.00"), (f"[{SAVINGS}]", "-600.00")]),
            (
                "ask",
                [
                    (SALARY, "4000.00"),
                    (TAXES, "-900.00"),
                    (f"[{SAVINGS}]", "-600.00"),
                    (SALARY, "-100.00"),
                ],
            ),
        ],
    )
    def test_an_estimate_apart_from_the_lines_follows_the_rule(
        self, seeded: None, client: TestClient, rule: str, expected: list[tuple[str, str]]
    ) -> None:
        """An estimated occurrence enters at its estimate; the account line
        keeps its amount, and under ``ask`` the difference waits on the
        schedule's category instead of asking."""
        schedule, occurrence = _entered(
            client,
            amount_type="estimated",
            estimate_basis="last",
            amount="2400.00",
            on_difference=rule,
        )
        assert _amounts(_lines_of(client, occurrence)) == [(t, Decimal(a)) for t, a in expected]
        assert _occurrence_legs(schedule["id"], CHECKING) == [("pending", Decimal("2400.0000"))]
        _zero_sum()

    def test_a_closed_line_account_is_left_out_of_automatic_entry(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser import due_entries
        from purser.db import get_sessionmaker

        tomorrow = today() + timedelta(days=1)
        schedule = _paycheck(
            client,
            lines=TWO_ACCOUNT_LINES,
            dtstart=tomorrow.isoformat(),
            autopost_policy="auto_post",
        )
        reserve = next(a["id"] for a in client.get("/accounts").json() if a["path"] == RESERVE)
        resp = client.post(f"/accounts/{reserve}/close", json={})
        assert resp.status_code == 200, resp.text

        with get_sessionmaker().begin() as session:
            due_entries.promote(session, today=tomorrow)

        assert _occurrence_legs(schedule["id"], RESERVE, tomorrow) == []
        assert _occurrence_legs(schedule["id"], SAVINGS, tomorrow) == [("pending", SAVINGS_LINE)]
        assert _occurrence_legs(schedule["id"], CHECKING, tomorrow) == [
            ("pending", Decimal("2100.0000"))
        ]
        # The closed line's 400.00 waits on an uncategorized line; the other
        # lines keep their amounts.
        with _session() as session:
            entry = session.execute(
                text(
                    "SELECT id FROM transactions WHERE schedule_id = :s AND date = :d "
                    "AND status = 'pending'"
                ),
                {"s": schedule["id"], "d": tomorrow},
            ).scalar_one()
        assert _amounts(_lines_of(client, str(entry))) == [
            (SALARY, Decimal("4000.00")),
            (TAXES, Decimal("-900.00")),
            (f"[{SAVINGS}]", Decimal("-600.00")),
            ("income.uncategorized", Decimal("-400.00")),
        ]
        _zero_sum()

    def test_a_line_account_another_writer_holds_is_not_waited_for(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Decision 308 (review): a line account read before the schedule's
        lock is taken afterwards without waiting; held elsewhere, entry is
        refused, and automatic entry leaves the occurrence for its next pass."""
        from purser import due_entries
        from purser.models import Schedule

        schedule = _paycheck(client)
        errors: list[BaseException] = []

        def enter() -> None:
            try:
                with _session() as session:
                    owner = session.get_one(Schedule, uuid.UUID(schedule["id"]))
                    due_entries._hold_line_accounts(session, owner)
            except BaseException as exc:  # reported to the test thread
                errors.append(exc)

        with migrated_engine.connect() as holder:
            holder.execute(
                text("SELECT id FROM accounts WHERE path = :p FOR NO KEY UPDATE"), {"p": SAVINGS}
            )
            worker = threading.Thread(target=enter)
            worker.start()
            worker.join(timeout=20)
            assert not worker.is_alive(), "entry waited for the line account"
            holder.rollback()
        assert len(errors) == 1 and isinstance(errors[0], due_entries.LinesBusy)


class TestSettlement:
    @pytest.mark.parametrize("b_first", [True, False])
    def test_either_order_ends_with_one_line_on_the_receiving_account(
        self, seeded: None, client: TestClient, b_first: bool
    ) -> None:
        _connect(CHECKING, SAVINGS)
        _, occurrence = _entered(client)
        if b_first:
            _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
            _settle_b_rows()
            assert _live_merges() == 1
        bank = _feed()
        _match(client, occurrence, bank)
        if not b_first:
            _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
            _settle_b_rows()
        assert _amounts(_lines_of(client, bank)) == EXPECTED_LINES
        assert _live_merges() == 1
        assert _balances(client) == {CHECKING: Decimal("2500.00"), SAVINGS: SAVINGS_LINE}
        _zero_sum()

    @pytest.mark.parametrize(
        ("rule", "expected"),
        [
            ("line", [(SALARY, "4003.12"), (TAXES, "-900.00"), (f"[{SAVINGS}]", "-600.00")]),
            (
                "category",
                [
                    (SALARY, "4000.00"),
                    (TAXES, "-900.00"),
                    (f"[{SAVINGS}]", "-600.00"),
                    (BONUS, "3.12"),
                ],
            ),
            (
                "ask",
                [
                    (SALARY, "4000.00"),
                    (TAXES, "-900.00"),
                    (f"[{SAVINGS}]", "-600.00"),
                    ("income.uncategorized", "3.12"),
                ],
            ),
        ],
    )
    def test_a_different_amount_never_touches_the_settled_account_line(
        self, seeded: None, client: TestClient, rule: str, expected: list[tuple[str, str]]
    ) -> None:
        _connect(CHECKING, SAVINGS)
        fields: dict[str, Any] = {"on_difference": rule}
        if rule == "category":
            fields["difference_target"] = BONUS
        _, occurrence = _entered(client, **fields)
        _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        _settle_b_rows()
        assert _live_merges() == 1
        bank = _feed("2503.12")
        _match(client, occurrence, bank)
        assert _amounts(_lines_of(client, bank)) == [(t, Decimal(a)) for t, a in expected]
        assert _live_merges() == 1
        assert _split_cards(client) == []
        assert _balances(client)[SAVINGS] == SAVINGS_LINE
        # Under ask the uncategorized line flags the bank row for review.
        head = client.get(f"/transactions/{_head(bank)}").json()
        assert head["needs_review"] is (rule == "ask")
        _zero_sum()

    @pytest.mark.parametrize("undo", ["unmatch", "review"])
    def test_undo_returns_the_entry_with_its_merge(
        self, seeded: None, client: TestClient, undo: str
    ) -> None:
        _connect(CHECKING, SAVINGS)
        schedule, occurrence = _entered(client)
        bank = _feed()
        match_id = _match(client, occurrence, bank)
        _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        _settle_b_rows()
        assert _live_merges() == 1
        before = _balances(client)

        resp = client.post(f"/matching/{match_id}/{undo}")
        assert resp.status_code == 200, resp.text

        reopened, status = _today_occurrence(schedule["id"])
        assert status == "pending"
        assert _amounts(_lines_of(client, reopened)) == EXPECTED_LINES
        assert _lines_of(client, bank) == []
        assert _live_merges() == 1
        # The entry counts on checking again beside the bank row it no longer
        # settles; savings is untouched.
        assert _balances(client) == {
            CHECKING: before[CHECKING] + Decimal("2500.00"),
            SAVINGS: before[SAVINGS],
        }
        _zero_sum()

    @pytest.mark.parametrize("b_first", [True, False])
    def test_a_pending_bank_row_and_its_posted_successor(
        self, seeded: None, client: TestClient, b_first: bool
    ) -> None:
        from purser.feed import reconcile
        from purser.models import Transaction

        _connect(CHECKING, SAVINGS)
        _, occurrence = _entered(client)
        if b_first:
            _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
            _settle_b_rows()
        pending = _feed(status="pending")
        _match(client, occurrence, pending)
        assert _amounts(_lines_of(client, pending)) == EXPECTED_LINES
        posted = _feed()
        with _session() as session:
            old = session.get_one(Transaction, uuid.UUID(pending))
            new = session.get_one(Transaction, uuid.UUID(posted))
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        if not b_first:
            _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
            _settle_b_rows()
        assert _amounts(_lines_of(client, posted)) == EXPECTED_LINES
        assert _live_merges() == 1
        assert _balances(client) == {CHECKING: Decimal("2500.00"), SAVINGS: SAVINGS_LINE}
        _zero_sum()


class TestWaitingForTheBank:
    """A split waits for the bank on its own leg only (decision 308): an
    entered paycheck on an account with no feed can be posted even when its
    [Account] line's account has one."""

    def test_post_an_entered_split_whose_line_account_has_a_feed(
        self, seeded: None, client: TestClient
    ) -> None:
        _connect(SAVINGS)
        _, occurrence = _entered(client)
        row = client.get(f"/transactions/{occurrence}").json()
        assert not row.get("waiting_for_bank"), row
        resp = client.post(f"/transactions/{occurrence}/post")
        assert resp.status_code == 200, resp.text
        assert client.get(f"/transactions/{occurrence}").json()["status"] == "posted"

    def test_mark_paid_with_a_date_on_an_automatic_schedule(
        self, seeded: None, client: TestClient
    ) -> None:
        """The date edit enters the occurrence first; posting it must not then
        wait for the line account's bank row."""
        _connect(SAVINGS)
        tomorrow = today() + timedelta(days=1)
        schedule = _paycheck(client, dtstart=tomorrow.isoformat(), autopost_policy="auto_post")
        with _session() as session:
            occurrence = str(
                session.execute(
                    text("SELECT id FROM transactions WHERE schedule_id = :s AND date = :d"),
                    {"s": schedule["id"], "d": tomorrow},
                ).scalar_one()
            )
        resp = client.post(f"/expected/{occurrence}/settle", json={"date": today().isoformat()})
        assert resp.status_code == 200, resp.text
        row = client.get(f"/transactions/{occurrence}").json()
        assert row["status"] == "posted"
        assert _amounts(_lines_of(client, occurrence)) == EXPECTED_LINES

    def test_the_waiting_savings_line_is_listed_as_a_split_entry(
        self, seeded: None, client: TestClient
    ) -> None:
        _connect(SAVINGS)
        _, occurrence = _entered(client)
        listed = client.get(
            "/transactions", params={"account": SAVINGS, "status": "unmatched"}
        ).json()
        rows = listed["items"] if isinstance(listed, dict) else listed
        (row,) = [r for r in rows if r["id"] == occurrence]
        assert row["unmatched"] == "split_entry"


class TestPlannedSettlement:
    def test_confirming_against_a_pending_row_splits_it_at_once(
        self, seeded: None, client: TestClient
    ) -> None:
        """Decision 308 (amends 189): the template no longer waits for the
        posted row, so the receiving account counts its line from the match."""
        schedule = _paycheck(client)
        occurrence, _ = _today_occurrence(schedule["id"])
        pending = _feed(status="pending")
        _match(client, occurrence, pending)
        assert _amounts(_lines_of(client, pending)) == EXPECTED_LINES
        assert _balances(client)[SAVINGS] == SAVINGS_LINE
        _zero_sum()


class TestMarkPaid:
    @pytest.mark.parametrize("path", ["/transactions/{}/post", "/expected/{}/settle"])
    def test_mark_paid_writes_the_split(self, seeded: None, client: TestClient, path: str) -> None:
        schedule = _paycheck(client)
        occurrence, _ = _today_occurrence(schedule["id"])
        resp = client.post(path.format(occurrence))
        assert resp.status_code == 200, resp.text
        row = client.get(f"/transactions/{occurrence}").json()
        assert row["status"] == "posted"
        assert _amounts(_lines_of(client, occurrence)) == EXPECTED_LINES
        assert _balances(client) == {CHECKING: Decimal("2500.00"), SAVINGS: SAVINGS_LINE}
        assert client.get(f"/schedules/{schedule['id']}").json()["next_due"] > today().isoformat()
        _zero_sum()

    @pytest.mark.parametrize("path", ["/transactions/{}/post", "/expected/{}/settle"])
    @pytest.mark.parametrize(
        "fields", [{}, {"lines": None, "amount": "2500.00"}], ids=["split", "one category"]
    )
    def test_one_with_a_proposed_match_is_refused_until_it_is_decided(
        self, seeded: None, client: TestClient, path: str, fields: dict[str, Any]
    ) -> None:
        """The proposed bank row already counts, so posting the occurrence
        beside it would count the payment twice, and it was posted without
        its split (#1609). It stays planned, as with Enter; once the match is
        rejected it posts with its lines."""
        schedule = _paycheck(client, **fields)
        occurrence, _ = _today_occurrence(schedule["id"])
        bank = _feed()
        match_id = _propose(occurrence, bank)
        for body in (None, {"amount": "2400.00"}):
            resp = client.post(path.format(occurrence), json=body)
            assert resp.status_code == 422, resp.text
            # A person reads the sentence, so the ids are beside it.
            assert resp.json()["detail"] == {
                "code": "match_proposed",
                "message": f"the bank transaction of {today().isoformat()} is proposed for this "
                "occurrence: confirm that match, or reject it and then mark the occurrence paid",
                "match_id": match_id,
                "posted_id": bank,
            }
        assert _today_occurrence(schedule["id"]) == (occurrence, "expected")
        assert _balances(client)[CHECKING] == Decimal("2500.00")
        (proposal,) = client.get("/matching/proposed").json()
        assert proposal["id"] == match_id

        assert client.post(f"/matching/{match_id}/reject").status_code == 200
        resp = client.post(path.format(occurrence))
        assert resp.status_code == 200, resp.text
        assert client.get(f"/transactions/{occurrence}").json()["status"] == "posted"
        assert _amounts(_lines_of(client, occurrence)) == ([] if fields else EXPECTED_LINES)
        _zero_sum()

    def test_a_posted_split_settles_each_account_line(
        self, seeded: None, client: TestClient
    ) -> None:
        """A posted entered split is corrected when its first line settles;
        the correction carries its entry terms, so the second line still
        waits for its own row (review B1)."""
        schedule = _paycheck(client, lines=TWO_ACCOUNT_LINES)
        occurrence, _ = _today_occurrence(schedule["id"])
        resp = client.post(f"/transactions/{occurrence}/post")
        assert resp.status_code == 200, resp.text
        _connect(SAVINGS, RESERVE)
        _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        _settle_b_rows()
        assert _live_merges() == 1
        _feed("400.00", account=RESERVE, payee="ACME TRANSFER")
        _settle_b_rows()
        assert _live_merges() == 2
        balances = {
            a["path"]: Decimal(a["balance"])
            for a in client.get("/accounts", params={"include_balances": True}).json()
        }
        assert (balances[SAVINGS], balances[RESERVE]) == (SAVINGS_LINE, Decimal("400.00"))
        _zero_sum()


class TestBudgets:
    def test_account_line_items_never_count(self, seeded: None, client: TestClient) -> None:
        from purser import budgets
        from purser.db import get_sessionmaker

        start = today() + timedelta(days=5)
        _paycheck(client, dtstart=start.isoformat())
        # The receiving account is another schedule's own account too.
        resp = client.post(
            "/schedules",
            json={
                "account": SAVINGS,
                "category": BONUS,
                "amount": "10.00",
                "rrule": "FREQ=MONTHLY",
                "dtstart": start.isoformat(),
                "payee": "Example interest",
            },
        )
        assert resp.status_code == 201, resp.text
        with get_sessionmaker()() as session:
            found = budgets._scheduled_occurrences(
                session, today=today(), start=today(), end=today() + timedelta(days=90)
            )
        assert found
        assert {(o.category, o.amount) for o in found} == {
            (SALARY, Decimal("2500.0000")),
            (BONUS, Decimal("10.0000")),
        }


# ---------------------------------------------------------------------------
# Property: entry keeps the occurrence's amount and writes a balanced split
# ---------------------------------------------------------------------------


@settings(
    max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    rule=st.sampled_from(["line", "category", "ask", "uncategorized"]),
    cents=st.integers(min_value=-200000, max_value=200000),
)
def test_entry_keeps_the_amount_and_the_account_line(
    migrated_engine: Engine, client: TestClient, rule: str, cents: int
) -> None:
    from tests.conftest import ADMIN_SETUP

    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed_pay(client)
    amount = Decimal("2500.00") + Decimal(cents) / 100
    if amount == 0:
        return
    fields: dict[str, Any] = {"on_difference": rule}
    if rule == "category":
        fields["difference_target"] = BONUS
    schedule, occurrence = _entered(
        client, amount_type="estimated", estimate_basis="last", amount=str(amount), **fields
    )
    assert _occurrence_legs(schedule["id"], CHECKING) == [
        ("pending", amount.quantize(Decimal("0.0001")))
    ]
    lines = _lines_of(client, occurrence)
    assert sum((value for _, value in lines), Decimal(0)) == amount
    assert (f"[{SAVINGS}]", Decimal("-600.00")) in _amounts(lines)
    _zero_sum()
