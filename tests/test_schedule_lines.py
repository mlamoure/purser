"""Split lines on a schedule and the difference rule (#1079 parts 2 and 3,
decision 189; amends 118).

A synthetic paycheck: 2500.00 into checking, written as gross pay 4000.00,
taxes -900.00 and 600.00 to savings. Dates come from the pinned clock (#533);
money is Decimal everywhere (guardrail 1).
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from tests.conftest import reset_db, today
from tests.revision_rows import exact_revision
from tests.test_hand_entry_settlement import CHECKING, SAVINGS, _connect, _seed, _session

SALARY = "income.salary"
BONUS = "income.bonus"
TAXES = "expenses.taxes"
UNCATEGORIZED = "expenses.uncategorized"
PAY = "2500.00"
LINES = [
    {"category": SALARY, "amount": "4000.00", "memo": "Gross pay"},
    {"category": TAXES, "amount": "-900.00"},
    {"category": f"[{SAVINGS}]", "amount": "-600.00"},
]


def _seed_pay(client: TestClient) -> None:
    _seed(client)
    for name, type_, path in [
        ("Salary", "category_income", SALARY),
        ("Bonus", "category_income", BONUS),
        ("Taxes", "category_expense", TAXES),
    ]:
        resp = client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed_pay(admin_client)


def _paycheck(client: TestClient, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "account": CHECKING,
        "category": SALARY,
        "rrule": "FREQ=MONTHLY",
        "dtstart": today().isoformat(),
        "payee": "Acme Payroll",
        "lines": LINES,
        # A new split schedule leaves a difference uncategorized (decision
        # 492, test_uncategorized_difference); these tests read the line rule.
        "on_difference": "line",
        # Planned until a bank row settles it: these tests read how a planned
        # occurrence's template splits the bank row (decision 189). An
        # entered occurrence is a split itself (decision 308,
        # test_scheduled_split_lines).
        "autopost_policy": "wait_for_match",
        **fields,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    out: dict[str, Any] = resp.json()
    return out


def _occurrence(client: TestClient, schedule_id: str) -> str:
    instances = client.get(f"/schedules/{schedule_id}").json()["instances"]
    (occurrence,) = [i for i in instances if i["date"] == today().isoformat()]
    tx_id: str = occurrence["transaction_id"]
    return tx_id


def _feed(
    amount: str = PAY, *, status: str = "posted", account: str = CHECKING, payee: str = "ACME"
) -> str:
    """A bank-feed row as the importer lands one (origin import, a fetch)."""
    from purser import crypto, ledger
    from purser.core import ledger as core
    from purser.models import Connection, RawFetch

    with _session() as session:
        conn = Connection(provider="simplefin")
        session.add(conn)
        session.flush()
        fetch = RawFetch(
            connection_id=conn.id, content_hash=uuid.uuid4().hex, payload_enc=crypto.encrypt("{}")
        )
        session.add(fetch)
        session.flush()
        tx = ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=UNCATEGORIZED,
            amount=Decimal(amount),
            date=today(),
            payee_name=payee,
            description="SYNTHETIC PAYROLL",
            requested_status=core.Status(status),
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=fetch.id,
            content_hash=uuid.uuid4().hex,
        )
        session.commit()
        return str(tx.id)


def _match(client: TestClient, occurrence: str, bank: str) -> str:
    resp = client.post("/matching/match", json={"expected_id": occurrence, "posted_id": bank})
    assert resp.status_code == 200, resp.text
    match_id: str = resp.json()["id"]
    return match_id


def _file_by_rule(client: TestClient, category: str) -> None:
    """A new rule files the payroll rows under ``category``, past ones too."""
    ids = {c["path"]: c["id"] for c in client.get("/categories").json()}
    body = {
        "type": "categorize",
        "match_field": "description",
        "match_mode": "contains",
        "match_text": "SYNTHETIC PAYROLL",
        "category_id": ids[category],
        "activate": True,
    }
    rule = client.post("/rules", json=body).json()["id"]
    resp = client.post(f"/rules/{rule}/apply-history", json={"dry_run": False, "posted": "correct"})
    assert resp.status_code == 200, resp.text


def _head(bank: str) -> str:
    from purser import lineage

    with _session() as session:
        root = uuid.UUID(bank)
        return str(lineage.current_rows(session, [root])[root])


def _lines_of(client: TestClient, bank: str) -> list[tuple[str, Decimal]]:
    detail = client.get(f"/transactions/{_head(bank)}").json()
    split = detail.get("split") or {"lines": []}
    return [(line["target"], Decimal(line["amount"])) for line in split["lines"]]


def _postings(bank: str) -> list[tuple[str, str]]:
    with _session() as session:
        rows = session.execute(
            text(
                "SELECT a.path::text, p.amount::text FROM postings p "
                "JOIN accounts a ON a.id = p.account_id WHERE p.transaction_id = :t ORDER BY 1, 2"
            ),
            {"t": _head(bank)},
        ).all()
    return [(r[0], r[1]) for r in rows]


def _balances(client: TestClient) -> dict[str, Decimal]:
    return {
        a["path"]: Decimal(a["balance"])
        for a in client.get("/accounts", params={"include_balances": True}).json()
        if a["path"] in (CHECKING, SAVINGS)
    }


def _zero_sum() -> None:
    with _session() as session:
        unbalanced = session.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "WHERE t.status IN ('pending', 'posted') GROUP BY t.id, p.currency "
                "HAVING SUM(p.amount) <> 0"
            )
        ).all()
    assert unbalanced == []


def _split_cards(client: TestClient) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = client.get("/suggestions", params={"kind": "split"}).json()
    return cards


# ---------------------------------------------------------------------------
# Writing lines on a schedule
# ---------------------------------------------------------------------------


class TestWritingLines:
    def test_lines_on_create_set_a_fixed_amount_and_read_back(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client)
        assert Decimal(schedule["amount"]) == Decimal(PAY)
        detail = client.get(f"/schedules/{schedule['id']}").json()
        assert [(line["category"], Decimal(line["amount"])) for line in detail["lines"]] == [
            (SALARY, Decimal("4000.00")),
            (TAXES, Decimal("-900.00")),
            (f"[{SAVINGS}]", Decimal("-600.00")),
        ]
        assert detail["lines"][0]["memo"] == "Gross pay"
        assert detail["on_difference"] == "line" and detail["difference_target"] is None
        # The occurrence stays one flat row in the schedule's category.
        occurrence = client.get(f"/transactions/{_occurrence(client, schedule['id'])}").json()
        assert occurrence["category_path"] == SALARY
        assert Decimal(occurrence["amount"]) == Decimal(PAY)

    def test_an_estimated_amount_is_left_to_its_estimate(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(
            client, amount_type="estimated", estimate_basis="last", amount="2400.00"
        )
        assert Decimal(schedule["amount"]) == Decimal("2400.00")

    def test_lines_from_a_split_transaction_in_one_call(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client, lines=None, amount=PAY)
        pay = _feed()
        resp = client.put(
            f"/transactions/{pay}/split",
            json={"lines": [{**line, "memo": line.get("memo")} for line in LINES]},
        )
        assert resp.status_code == 200, resp.text
        split_row = resp.json()["transaction_id"]
        resp = client.patch(f"/schedules/{schedule['id']}", json={"lines_from": split_row})
        assert resp.status_code == 200, resp.text
        assert [line["category"] for line in resp.json()["lines"]] == [
            SALARY,
            TAXES,
            f"[{SAVINGS}]",
        ]

    def test_empty_lines_clear_them(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        resp = client.patch(f"/schedules/{schedule['id']}", json={"lines": []})
        assert resp.status_code == 200, resp.text
        assert resp.json()["lines"] == []

    @pytest.mark.parametrize(
        ("fields", "words"),
        [
            ({"lines": LINES[:1]}, "two or more"),
            ({"on_difference": "category"}, "needs difference_target"),
            ({"difference_target": BONUS}, "none of the schedule's lines"),
            ({"on_difference": "ask", "difference_target": TAXES}, "takes no target"),
            (
                {"lines": [{"category": f"[{CHECKING}]", "amount": "1.00"}, LINES[0]]},
                "own account",
            ),
        ],
    )
    def test_refusals(
        self, seeded: None, client: TestClient, fields: dict[str, Any], words: str
    ) -> None:
        schedule = _paycheck(client)
        resp = client.patch(f"/schedules/{schedule['id']}", json=fields)
        assert resp.status_code == 422, resp.text
        assert words in resp.text

    def test_a_transfer_schedule_takes_no_lines(self, seeded: None, client: TestClient) -> None:
        resp = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "counterparty_account": SAVINGS,
                "rrule": "FREQ=MONTHLY",
                "amount": "-100.00",
                "lines": [
                    {"category": TAXES, "amount": "-50.00"},
                    {"category": TAXES, "amount": "-50.00"},
                ],
            },
        )
        assert resp.status_code == 422, resp.text
        assert "transfer schedule takes no lines" in resp.text


# ---------------------------------------------------------------------------
# Applying lines when an occurrence settles
# ---------------------------------------------------------------------------


class TestSettling:
    def test_the_posted_row_is_split_into_the_lines(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        bank = _feed()
        before = _balances(client)
        _match(client, _occurrence(client, schedule["id"]), bank)
        assert _lines_of(client, bank) == [
            (SALARY, Decimal("4000.00")),
            (TAXES, Decimal("-900.00")),
            (f"[{SAVINGS}]", Decimal("-600.00")),
        ]
        # The bank leg keeps the bank's amount; the savings line counts there.
        assert ("assets.checking", "2500.0000") in _postings(bank)
        after = _balances(client)
        assert after[CHECKING] == before[CHECKING]
        assert after[SAVINGS] == before[SAVINGS] + Decimal("600.00")
        _zero_sum()
        history = client.get(f"/transactions/{_head(bank)}/history").json()["changes"]
        assert any(c["label"] == "Split by its schedule" for c in history)

    def test_the_matcher_on_its_own_splits_it_too(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, payee="ACME")
        bank = _feed()
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1, stats
        assert len(_lines_of(client, bank)) == 3
        assert exact_revision(_occurrence_any(client, schedule["id"]))["status"] == "void"

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            (
                {},
                [(SALARY, "4003.12"), (TAXES, "-900.00"), (f"[{SAVINGS}]", "-600.00")],
            ),
            (
                {"difference_target": TAXES},
                [(SALARY, "4000.00"), (TAXES, "-896.88"), (f"[{SAVINGS}]", "-600.00")],
            ),
            (
                {"on_difference": "category", "difference_target": BONUS},
                [
                    (SALARY, "4000.00"),
                    (TAXES, "-900.00"),
                    (f"[{SAVINGS}]", "-600.00"),
                    (BONUS, "3.12"),
                ],
            ),
        ],
    )
    def test_the_difference_rule(
        self,
        seeded: None,
        client: TestClient,
        fields: dict[str, Any],
        expected: list[tuple[str, str]],
    ) -> None:
        schedule = _paycheck(client, **fields)
        bank = _feed("2503.12")
        _match(client, _occurrence(client, schedule["id"]), bank)
        assert _lines_of(client, bank) == [(t, Decimal(a)) for t, a in expected]
        history = client.get(f"/transactions/{_head(bank)}/history").json()["changes"]
        (split,) = [c for c in history if c["label"] == "Split by its schedule"]
        assert "3.12 added to" in (split["detail"] or "")
        _zero_sum()

    def test_ask_with_a_difference_offers_the_card(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, on_difference="ask")
        bank = _feed("2503.12")
        _match(client, _occurrence(client, schedule["id"]), bank)
        assert _lines_of(client, bank) == []
        detail = client.get(f"/transactions/{_head(bank)}").json()
        assert detail["category_path"] == SALARY
        (card,) = _split_cards(client)
        draft = card["draft"]
        assert draft["schedule_id"] == schedule["id"] and Decimal(draft["difference"]) == Decimal(
            "3.12"
        )
        assert [(line["target"], Decimal(line["amount"])) for line in draft["lines"]] == [
            (SALARY, Decimal("4003.12")),
            (TAXES, Decimal("-900.00")),
            (f"[{SAVINGS}]", Decimal("-600.00")),
        ]
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert len(_lines_of(client, bank)) == 3

    def test_undoing_the_match_withdraws_the_card(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, on_difference="ask")
        bank = _feed("2503.12")
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        assert len(_split_cards(client)) == 1
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _split_cards(client) == []
        assert client.get(f"/transactions/{_head(bank)}").json()["category_path"] == UNCATEGORIZED

    def test_ask_with_the_exact_amount_splits(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client, on_difference="ask")
        bank = _feed()
        _match(client, _occurrence(client, schedule["id"]), bank)
        assert len(_lines_of(client, bank)) == 3
        assert _split_cards(client) == []

    def test_a_pending_row_is_split_at_once_and_carried_when_it_posts(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser.feed import reconcile
        from purser.models import Transaction

        schedule = _paycheck(client)
        pending = _feed(status="pending")
        _match(client, _occurrence(client, schedule["id"]), pending)
        # Confirming splits the pending row at once (decision 308, amending
        # 189), so the savings line counts from the match.
        assert len(_lines_of(client, pending)) == 3
        posted = _feed()
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert len(_lines_of(client, posted)) == 3
        _zero_sum()

    def test_a_person_s_category_is_left_alone(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        bank = _feed()
        resp = client.patch(f"/transactions/{bank}", json={"category": BONUS})
        assert resp.status_code == 200, resp.text
        bank_head = resp.json()["id"]
        _match(client, _occurrence(client, schedule["id"]), bank_head)
        assert _lines_of(client, bank) == []
        assert client.get(f"/transactions/{_head(bank)}").json()["category_path"] == BONUS

    def test_a_deleted_target_gives_the_card(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        taxes = next(c["id"] for c in client.get("/categories").json() if c["path"] == TAXES)
        resp = client.delete(f"/categories/{taxes}")
        assert resp.status_code == 204, resp.text
        bank = _feed()
        _match(client, _occurrence(client, schedule["id"]), bank)
        assert _lines_of(client, bank) == []
        (card,) = _split_cards(client)
        assert card["draft"]["schedule_id"] == schedule["id"]
        assert client.get(f"/transactions/{_head(bank)}").json()["category_path"] == SALARY


class TestSplitLikeLastTime:
    """A row a schedule with lines settles gets no "split like last time?"
    card of its own: the row is split already, or the schedule's card is the
    one card for the row (an open one takes the schedule's lines)."""

    def _last_time(self, client: TestClient) -> str:
        """A person's split of an earlier paycheck, and a new bank row the
        sweep offers "like last time" for."""
        from purser import splits

        earlier = _feed()
        resp = client.put(
            f"/transactions/{earlier}/split",
            json={
                "lines": [
                    {"category": SALARY, "amount": "3000.00"},
                    {"category": TAXES, "amount": "-500.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        bank = _feed("2503.12")
        with _session() as session:
            splits.sync_split_suggestions(session)
            session.commit()
        (card,) = _split_cards(client)
        assert card["draft"]["template_id"] is not None
        return bank

    @pytest.mark.parametrize("rule", ["line", "ask"])
    def test_one_card_at_most_and_it_is_the_schedule_s(
        self, seeded: None, client: TestClient, rule: str
    ) -> None:
        from purser import splits

        bank = self._last_time(client)
        schedule = _paycheck(client, on_difference=rule)
        _match(client, _occurrence(client, schedule["id"]), bank)
        with _session() as session:
            splits.sync_split_suggestions(session)
            session.commit()
        cards = _split_cards(client)
        if rule == "line":
            assert len(_lines_of(client, bank)) == 3 and cards == []
        else:
            (card,) = cards
            assert card["draft"]["schedule_id"] == schedule["id"]
            assert card["draft"]["template_id"] is None


def _occurrence_any(client: TestClient, schedule_id: str) -> str:
    with _session() as session:
        return str(
            session.execute(
                text(
                    "SELECT id FROM transactions WHERE schedule_id = :s AND date = :d "
                    "ORDER BY created_at LIMIT 1"
                ),
                {"s": schedule_id, "d": today()},
            ).scalar_one()
        )


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------


def _match_id(occurrence: str) -> str:
    with _session() as session:
        return str(
            session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": occurrence},
            ).scalar_one()
        )


class TestUndo:
    def test_the_split_goes_and_the_row_is_as_it_was(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client)
        bank = _feed("2503.12")
        before_postings = _postings(bank)
        before = _balances(client)
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, bank) == []
        assert _postings(bank) == before_postings
        assert _balances(client) == before
        _zero_sum()

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_a_rules_category_comes_back_as_the_rules(
        self, seeded: None, client: TestClient, status: str
    ) -> None:
        """Undo gives the row its earlier category; no person named it
        (#1611), so a later rule still replaces it."""
        from purser.models import CategoryChoice

        schedule = _paycheck(client)
        bank = _feed(status=status)
        _file_by_rule(client, BONUS)
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        assert len(_lines_of(client, bank)) == 3
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        params = {"account": CHECKING, "with_category_provenance": True}
        rows = client.get("/transactions", params=params).json()["items"]
        (row,) = [r for r in rows if r["origin"] != "schedule"]
        assert (row["category_path"], row["category_source"]) == (BONUS, "rule")
        with _session() as session:
            assert session.query(CategoryChoice).count() == 0
        _file_by_rule(client, SALARY)
        head = client.get(f"/transactions/{_head(bank)}").json()
        assert head["category_path"] == SALARY

    def test_a_merged_entry_is_released_first(self, seeded: None, client: TestClient) -> None:
        schedule = _paycheck(client)
        bank = _feed()
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        savings_row = _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        resp = client.post(
            "/merges",
            json={"entries": [{"transaction_id": _head(bank)}], "row_ids": [savings_row]},
        )
        assert resp.status_code in (200, 201), resp.text
        with _session() as session:
            merged = session.execute(
                text("SELECT count(*) FROM merges WHERE unmerged_at IS NULL")
            ).scalar_one()
        assert merged == 1
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, bank) == []
        with _session() as session:
            live = session.execute(
                text("SELECT count(*) FROM merges WHERE unmerged_at IS NULL")
            ).scalar_one()
        assert live == 0
        savings = client.get(f"/transactions/{_head(savings_row)}").json()
        assert savings["status"] == "posted" and savings["category_path"] == UNCATEGORIZED
        _zero_sum()

    def test_lines_a_person_changed_after_the_match_stay(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client)
        bank = _feed()
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        resp = client.put(
            f"/transactions/{_head(bank)}/split",
            json={
                "lines": [
                    {"category": SALARY, "amount": "3000.00"},
                    {"category": TAXES, "amount": "-500.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, bank) == [
            (SALARY, Decimal("3000.00")),
            (TAXES, Decimal("-500.00")),
        ]

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_a_payee_a_person_chose_stays_and_the_lines_go(
        self, seeded: None, client: TestClient, status: str
    ) -> None:
        schedule = _paycheck(client)
        bank = _feed(status=status)
        before = _postings(bank)
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        assert client.get(f"/transactions/{_head(bank)}").json()["payee"] == "Acme Payroll"
        resp = client.patch(f"/transactions/{_head(bank)}", json={"payee": "Day job"})
        assert resp.status_code == 200, resp.text
        assert len(_lines_of(client, bank)) == 3
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, bank) == []
        assert _postings(bank) == before
        assert client.get(f"/transactions/{_head(bank)}").json()["payee"] == "Day job"
        _zero_sum()

    @pytest.mark.parametrize("status", ["pending", "posted"])
    @pytest.mark.parametrize("unsplit", [False, True])
    def test_lines_a_person_changed_stay_and_the_payee_goes_back(
        self, seeded: None, client: TestClient, status: str, unsplit: bool
    ) -> None:
        schedule = _paycheck(client)
        bank = _feed(status=status)
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        if unsplit:
            resp = client.delete(f"/transactions/{_head(bank)}/split", params={"category": SALARY})
        else:
            lines = [
                {"category": SALARY, "amount": "3000.00"},
                {"category": TAXES, "amount": "-500.00"},
            ]
            resp = client.put(f"/transactions/{_head(bank)}/split", json={"lines": lines})
        assert resp.status_code == 200, resp.text
        before = _postings(bank)
        lines_before = _lines_of(client, bank)
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _postings(bank) == before
        assert _lines_of(client, bank) == lines_before
        assert client.get(f"/transactions/{_head(bank)}").json()["payee"] == "ACME"
        _zero_sum()

    def test_the_payee_goes_back_on_changed_lines_that_hold_a_merged_row(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client)
        bank = _feed()
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        savings_row = _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        resp = client.post(
            "/merges",
            json={"entries": [{"transaction_id": _head(bank)}], "row_ids": [savings_row]},
        )
        assert resp.status_code in (200, 201), resp.text
        lines = client.get(f"/transactions/{_head(bank)}").json()["split"]["lines"]
        (merged,) = [line for line in lines if line["backing_ids"]]
        requested = [
            {"category": SALARY, "amount": "3100.00"},
            {
                "category": merged["target"],
                "amount": merged["amount"],
                "backing_ids": merged["backing_ids"],
            },
        ]
        resp = client.put(f"/transactions/{_head(bank)}/split", json={"lines": requested})
        assert resp.status_code == 200, resp.text
        lines_before, before = _lines_of(client, bank), _balances(client)
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        head = client.get(f"/transactions/{_head(bank)}").json()
        assert head["payee"] == "ACME"
        assert _lines_of(client, bank) == lines_before
        assert any(line["backing_ids"] for line in head["split"]["lines"])
        assert _balances(client) == before
        _zero_sum()

    @pytest.mark.parametrize("merged", [False, True])
    def test_line_memos_a_reviewed_edit_wrote_stay_with_their_lines(
        self, seeded: None, client: TestClient, merged: bool
    ) -> None:
        schedule = _paycheck(client)
        bank = _feed()
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        if merged:
            row = _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
            resp = client.post(
                "/merges", json={"entries": [{"transaction_id": _head(bank)}], "row_ids": [row]}
            )
            assert resp.status_code in (200, 201), resp.text

        def lines() -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = client.get(f"/transactions/{_head(bank)}").json()[
                "split"
            ]["lines"]
            return found

        body: dict[str, Any] = {
            "account": CHECKING,
            "lines": [
                {
                    "category": line["target"],
                    "amount": line["amount"],
                    "memo": line["memo"] if line["target"] == f"[{SAVINGS}]" else "My own words",
                }
                for line in lines()
            ],
        }
        preview = client.post(f"/transactions/{_head(bank)}/edit-preview", json=body)
        assert preview.status_code == 200, preview.text
        body |= {
            "preview_token": preview.json()["preview_token"],
            "retry_key": str(uuid.uuid4()),
        }
        resp = client.post(f"/transactions/{_head(bank)}/edit-apply", json=body)
        assert resp.status_code == 200, resp.text
        edited = lines()
        assert [line["memo"] for line in edited].count("My own words") == 2
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert [(line["target"], line["memo"]) for line in lines()] == [
            (line["target"], line["memo"]) for line in edited
        ]
        assert client.get(f"/transactions/{_head(bank)}").json()["payee"] == "ACME"
        _zero_sum()

    def test_a_payee_chosen_on_the_pending_stays_when_it_posted(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser.feed import reconcile
        from purser.models import Transaction

        schedule = _paycheck(client)
        pending = _feed(status="pending")
        match_id = _match(client, _occurrence(client, schedule["id"]), pending)
        resp = client.patch(f"/transactions/{pending}", json={"payee": "Day job"})
        assert resp.status_code == 200, resp.text
        posted = _feed()
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert len(_lines_of(client, posted)) == 3
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, posted) == []
        assert client.get(f"/transactions/{_head(posted)}").json()["payee"] == "Day job"


class TestUndoThenSettleAgain:
    def _live_merges(self) -> int:
        with _session() as session:
            count: int = session.execute(
                text("SELECT count(*) FROM merges WHERE unmerged_at IS NULL")
            ).scalar_one()
        return count

    def test_the_other_account_s_row_attaches_again(self, seeded: None, client: TestClient) -> None:
        """An undo's unmerge is mechanical: it records no rejection, so when
        the occurrence settles again the savings row attaches on its own."""
        from purser import matching

        _connect(CHECKING, SAVINGS)  # a split entry waits on a bank-fed account
        schedule = _paycheck(client)
        bank = _feed()
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        _feed("600.00", account=SAVINGS, payee="ACME TRANSFER")
        matching.run_matching_job()
        assert self._live_merges() == 1
        reopened = client.post(f"/matching/{match_id}/unmatch")
        assert reopened.status_code == 200, reopened.text
        assert self._live_merges() == 0
        _match(client, reopened.json()["recreated_expected_id"], _head(bank))
        assert len(_lines_of(client, bank)) == 3
        matching.run_matching_job()
        assert self._live_merges() == 1
        before = _balances(client)
        assert before[SAVINGS] == Decimal("600.00")
        _zero_sum()

    def test_carry_then_undo_gives_the_successor_back(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser.feed import reconcile
        from purser.models import Transaction

        schedule = _paycheck(client)
        pending = _feed(status="pending")
        match_id = _match(client, _occurrence(client, schedule["id"]), pending)
        posted = _feed()
        before = _postings(posted)
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert len(_lines_of(client, posted)) == 3
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _lines_of(client, posted) == []
        assert _postings(posted) == before
        head = client.get(f"/transactions/{_head(posted)}").json()
        assert head["origin"] == "rule"  # automation's again, as a flat undo leaves it
        _zero_sum()


class TestSettleNeverWaitsForTheRowsAccount:
    """The LOCK ORDER (accounts, then rows): the matcher holds the bank row
    when it splits it, so it takes the row's own account without waiting
    too. A writer holding that account (an import, a person's split) never
    deadlocks with it: the row gets the split card instead."""

    def test_a_held_account_gives_the_card(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        import threading

        from purser import matching

        schedule = _paycheck(client, payee="ACME")
        bank = _feed()
        errors: list[BaseException] = []

        def run() -> None:
            try:
                with _session() as session:
                    matching.run_matching(session, actor_token_id=None)
                    session.commit()
            except BaseException as exc:  # reported to the test thread
                errors.append(exc)

        with migrated_engine.connect() as holder:
            holder.execute(
                text("SELECT id FROM accounts WHERE path = :p FOR NO KEY UPDATE"),
                {"p": SAVINGS},
            )
            worker = threading.Thread(target=run)
            worker.start()
            worker.join(timeout=20)
            assert not worker.is_alive(), "the matching pass waited for the account"
            holder.execute(text("SET LOCAL lock_timeout = '5s'"))
            holder.execute(
                text("SELECT id FROM transactions WHERE id = :b FOR UPDATE"), {"b": bank}
            )
            holder.rollback()
        assert errors == []
        assert _occurrence_status(schedule["id"]) == "void"
        assert _lines_of(client, bank) == []
        (card,) = _split_cards(client)
        assert card["draft"]["schedule_id"] == schedule["id"]


def _occurrence_status(schedule_id: str) -> str:
    with _session() as session:
        status: str = session.execute(
            text(
                "SELECT status FROM transactions WHERE schedule_id = :s AND date = :d "
                "ORDER BY created_at LIMIT 1"
            ),
            {"s": schedule_id, "d": today()},
        ).scalar_one()
    return status


class TestTheOneAutomaticSplit:
    def test_only_the_row_the_match_settled(self, seeded: None, client: TestClient) -> None:
        from purser import replacement, splits
        from purser.models import Match, Transaction

        schedule = _paycheck(client)
        bank = _feed()
        other = _feed("12.00", payee="ELSEWHERE")
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        with _session() as session:
            match = session.get_one(Match, uuid.UUID(match_id))
            with pytest.raises(splits.SplitError, match="its confirmed match"):
                replacement.take(
                    session,
                    entry=session.get_one(Transaction, match.expected_id),
                    bank_row=session.get_one(Transaction, uuid.UUID(other)),
                    match=match,
                )

    def test_a_split_a_person_accepted_from_the_card_stays_on_undo(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule = _paycheck(client, on_difference="ask")
        bank = _feed("2503.12")
        match_id = _match(client, _occurrence(client, schedule["id"]), bank)
        (card,) = _split_cards(client)
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert len(_lines_of(client, bank)) == 3


class TestOverMcp:
    def test_an_agent_gives_a_paycheck_its_lines_in_one_call(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from tests.test_mcp import LiveServer, _mcp_call

        schedule = _paycheck(client, lines=None, amount=PAY)
        token = client.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]})
        assert token.status_code == 201, token.text
        server = LiveServer()
        server.start()
        try:
            (updated, listed) = _mcp_call(
                server.url,
                token.json()["token"],
                [
                    (
                        "update_schedule",
                        {
                            "schedule_id": schedule["id"],
                            "lines": LINES,
                            "on_difference": "category",
                            "difference_target": BONUS,
                        },
                    ),
                    ("list_schedules", {}),
                ],
            )
        finally:
            server.stop()
        assert updated["lines"] == 3 and updated["on_difference"] == "category", updated
        items = listed["result"] if isinstance(listed, dict) else listed
        (item,) = items
        assert [line["category"] for line in item["lines"]] == [SALARY, TAXES, f"[{SAVINGS}]"]
        assert item["difference_target"] == BONUS


# ---------------------------------------------------------------------------
# Property: the bank leg keeps its amount, lines sum to it, undo is exact
# ---------------------------------------------------------------------------


@settings(
    max_examples=16, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    rule=st.sampled_from(["line", "named", "category", "ask", "uncategorized"]),
    cents=st.integers(min_value=-50000, max_value=50000),
)
def test_the_bank_leg_and_the_lines_and_the_undo(
    migrated_engine: Engine, client: TestClient, rule: str, cents: int
) -> None:
    from tests.conftest import ADMIN_SETUP

    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed_pay(client)
    fields: dict[str, Any] = {
        "line": {},
        "named": {"difference_target": TAXES},
        "category": {"on_difference": "category", "difference_target": BONUS},
        "ask": {"on_difference": "ask"},
        "uncategorized": {"on_difference": "uncategorized"},
    }[rule]
    schedule = _paycheck(client, **fields)
    amount = Decimal(PAY) + Decimal(cents) / 100
    bank = _feed(str(amount))
    before_postings = _postings(bank)
    before = _balances(client)
    match_id = _match(client, _occurrence(client, schedule["id"]), bank)
    _zero_sum()
    lines = _lines_of(client, bank)
    real = [p for p in _postings(bank) if p[0] == CHECKING]
    assert real == [(CHECKING, f"{amount:.4f}")]
    if lines:
        assert sum((a for _, a in lines), Decimal(0)) == amount
    else:
        assert rule == "ask" and cents != 0
    # A planned occurrence never counted; the bank row's leg is unchanged.
    assert _balances(client)[CHECKING] == before[CHECKING]
    resp = client.post(f"/matching/{match_id}/unmatch")
    assert resp.status_code == 200, resp.text
    assert _postings(bank) == before_postings
    assert _balances(client) == before
    _zero_sum()
